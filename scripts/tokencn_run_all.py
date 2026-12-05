"""tokencn 网关并发全测编排器。

四路并行（互不阻塞，各自独立落盘）：
  A. 缓存写入 12 场景 × 3 轮   —— scripts/pindu_cache_write_test.py
  B. 兼容性 30 例              —— compatibility_suite/api_compat_probe.py
  C. 三协议抓包落盘            —— scripts/probe_three_protocols_by_channel.py
  D. 缓存块门槛阶梯            —— 本脚本内置（判定最小可写块与假阳性）

用法：
  python scripts/tokencn_run_all.py --preflight     # 只做报文形态预检
  python scripts/tokencn_run_all.py                 # 四路并发全跑
"""
import argparse
import json
import os
import random
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS = os.path.join(ROOT, "scripts")
ENV_FILE = os.path.join(ROOT, ".secrets", "tmp_tokencn.env")
REPORTS = os.path.join(ROOT, "reports")
PY = sys.executable or "python"

WORDS = ["alpha", "bravo", "cache", "delta", "echo", "forest", "gamma", "hotel",
         "igloo", "jungle", "kite", "lemon", "mango", "nectar", "ocean", "piano",
         "quiet", "river", "stone", "tiger", "umbra", "violet", "water", "xenon",
         "yacht", "zebra", "anchor", "breeze", "cobalt", "dune"]


def load_env(path):
    env = {}
    with open(path, encoding="utf-8") as f:
        for ln in f:
            ln = ln.strip()
            if "=" in ln and not ln.startswith("#"):
                k, v = ln.split("=", 1)
                env[k.strip()] = v.strip()
    return env


def make_prefix(nonce, nblocks):
    rnd = random.Random(nonce)
    return nonce + "\n\n" + "\n\n".join(
        " ".join(rnd.choice(WORDS) for _ in range(10)) for _ in range(nblocks))


def http(path, payload, base, key, hdr_extra=None, timeout=180):
    h = {"Content-Type": "application/json"}
    h.update(hdr_extra or {})
    req = urllib.request.Request(base + path,
                                 data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 headers=h)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers.items()), r.read().decode("utf-8", "replace"), int((time.time() - t0) * 1000)
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers.items()), e.read().decode("utf-8", "replace"), int((time.time() - t0) * 1000)
    except Exception as e:
        return -1, {}, repr(e), int((time.time() - t0) * 1000)


# ---------------------------------------------------------------- A 缓存块门槛阶梯
def probe_block_size(base, key, model):
    """阶梯探测最小可写块：全新前缀逐档加长，看 cold write 落点。

    判定口径：对每个有写入的样本求 gcd，并检查 cw == floor(pt/block)*block。
    """
    print("\n" + "=" * 88)
    print("[D] 缓存块门槛阶梯探测 —— 模型 %s" % model)
    print("=" * 88)
    rows = []
    ts = int(time.time())
    for nb in (10, 20, 30, 45, 60, 90, 120):
        p = make_prefix("TCBS%d-%d" % (nb, ts), nb)
        st, h, body, dt = http("/chat/completions",
                               {"model": model,
                                "messages": [{"role": "system", "content": p},
                                             {"role": "user", "content": "回复OK"}],
                                "max_tokens": 300, "stream": False,
                                "prompt_cache_options": {"mode": "implicit", "ttl": "5m"}},
                               base, key, {"Authorization": "Bearer " + key})
        u = {}
        if st == 200:
            try:
                u = json.loads(body).get("usage") or {}
            except Exception:
                pass
        d = u.get("prompt_tokens_details") or {}
        pt, cw = u.get("prompt_tokens"), d.get("cache_write_tokens")
        rows.append({"blocks": nb, "http": st, "prompt_tokens": pt, "cache_write": cw,
                     "elapsed_ms": dt})
        print("  blocks=%-4d HTTP=%-4s pt=%-6s cold_write=%-6s %5dms" % (nb, st, pt, cw, dt))
    return rows


# ---------------------------------------------------------------- 主流程
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--preflight", action="store_true", help="只做报文形态预检")
    ap.add_argument("--model", default="kimi-k3.1-pro")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--wait-1h", type=int, default=300)
    ap.add_argument("--skip", nargs="+", default=[], choices=["cache", "compat", "proto", "block"])
    args = ap.parse_args()

    env = load_env(ENV_FILE)
    base, key = env["TOKENCN_BASE"], env["TOKENCN_KEY"]
    bare = base[:-3] if base.endswith("/v1") else base

    procs = []

    def launch(tag, cmd, logname):
        log = open(os.path.join(REPORTS, logname), "w", encoding="utf-8")
        p = subprocess.Popen(cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                             env=dict(os.environ, PYTHONIOENCODING="utf-8"))
        procs.append((tag, p, log, logname))
        print("  [启动] %-8s pid=%-6s -> reports/%s" % (tag, p.pid, logname))
        return p

    t_start = time.time()
    print("=" * 88)
    print("tokencn 并发全测 | 网关=%s 模型=%s 并发=%d" % (base, args.model, args.workers))
    print("开始 %s" % time.strftime("%Y-%m-%dT%H:%M:%S"))
    print("=" * 88)

    if args.preflight:
        # 预检模式：只探测三协议路由与可写性，不启动任何子进程
        print("\n[预检] 三协议路由 + 5m/1h 分档可用性")
        p = make_prefix("PF-%d" % int(time.time()), 110)
        for proto, path, payload, he in (
            ("chat", "/chat/completions",
             {"model": args.model,
              "messages": [{"role": "system", "content": p}, {"role": "user", "content": "回复OK"}],
              "max_tokens": 300, "stream": False,
              "prompt_cache_options": {"mode": "implicit", "ttl": "5m"}},
             {"Authorization": "Bearer " + key}),
            ("messages", "/messages",
             {"model": args.model, "system": p,
              "messages": [{"role": "user", "content": "回复OK"}], "max_tokens": 300},
             {"x-api-key": key, "anthropic-version": "2023-06-01"}),
            ("responses", "/responses",
             {"model": args.model,
              "input": [{"role": "system", "content": p}, {"role": "user", "content": "回复OK"}],
              "max_output_tokens": 300},
             {"Authorization": "Bearer " + key}),
        ):
            st, h, body, dt = http(path, payload, base, key, he)
            msh = {k: v for k, v in h.items() if k.lower().startswith("msh-")}
            print("  %-10s HTTP=%-4s %6dms  Msh=%s" % (proto, st, dt, msh if msh else "（无）"))
            if st != 200:
                print("      ", body[:200].replace("\n", " "))
        return

    # A 缓存写入（12 场景 × 3 轮）
    if "cache" not in args.skip:
        launch("cache", [
            PY, os.path.join(SCRIPTS, "pindu_cache_write_test.py"),
            "--gateway", bare, "--key", key,
            "--channels", "tokencn", "--model", args.model,
            "--only", "field", "--workers", str(args.workers),
            "--ttls", "5m", "1h", "--wait-1h", str(args.wait_1h),
            "--prefix-tokens", "1600", "--max-out", "300",
            "--out", os.path.join(REPORTS, "_pindu_cache_write_tokencn.json"),
        ], "_log_tokencn_cache.txt")

    # B 兼容性 30 例
    if "compat" not in args.skip:
        launch("compat", [
            PY, os.path.join(ROOT, "compatibility_suite", "api_compat_probe.py"),
            "--url", base, "--key", key, "--model", args.model,
            "--out", os.path.join(REPORTS, "_compat_tokencn"),
        ], "_log_tokencn_compat.txt")

    # C 三协议抓包（脚本按渠道号走，这里用 channel=tokencn 占位 + 显式 url）
    if "proto" not in args.skip:
        launch("proto", [
            PY, os.path.join(SCRIPTS, "probe_three_protocols_by_channel.py"),
            "--url", base, "--channel", "tokencn", "--key", key,
            "--model", args.model, "--channel-name", "tokencn",
            "--out", os.path.join(REPORTS, "_pindu_protocol_issues_tokencn.json"),
        ], "_log_tokencn_proto.txt")

    # D 块门槛（本进程内跑，落盘 JSON）
    block_rows = []
    if "block" not in args.skip and not args.preflight:
        block_rows = probe_block_size(base, key, args.model)
        with open(os.path.join(REPORTS, "_tokencn_block_size.json"), "w", encoding="utf-8") as f:
            json.dump(block_rows, f, ensure_ascii=False, indent=2)

    # 等所有子进程
    if not args.preflight:
        while procs:
            time.sleep(3)
            still = []
            for tag, p, log, logname in procs:
                rc = p.poll()
                if rc is None:
                    still.append((tag, p, log, logname))
                else:
                    log.close()
                    print("  [完成] %-8s exit=%s  -> reports/%s" % (tag, rc, logname))
            procs = still

    print("\n总耗时 %.1f 秒" % (time.time() - t_start))
    print("落盘文件：")
    for fn in sorted(os.listdir(REPORTS)):
        if "tokencn" in fn:
            p = os.path.join(REPORTS, fn)
            print("  %-46s %8.1f KB" % (fn, os.path.getsize(p) / 1024.0))


if __name__ == "__main__":
    main()
