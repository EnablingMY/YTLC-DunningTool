# -*- coding: utf-8 -*-
"""
check_cn_conn.py - 大陆机器 -> 马来西亚 BOSS 三通道连通性自检 (单文件)

用途:
    在大陆的机器上执行, 检测到马来西亚现场三个服务的连通性:
      1) Oracle  DB   10.26.128.32:11521 (service cc)
      2) SSH          10.26.128.43:22
      3) HTTP API     http://10.26.128.43:7000 (jobservermgr)
    并给出结论与下一步建议 (隧道命令/白名单/监听重定向等提示)。

用法:
    python check_cn_conn.py                 # 全部检测 (含 tracert 路由)
    python check_cn_conn.py --no-trace      # 跳过路由追踪, 更快
    python check_cn_conn.py --no-auth       # 只做 TCP/HTTP 探测, 不做真实登录
    python check_cn_conn.py --config D:\\path\\config_cn.json
    python check_cn_conn.py --db-host 1.2.3.4 --db-port 11521 ^
        --ssh-host 5.6.7.8 --ssh-port 22022 --api http://5.6.7.8:7000

配置来源 (优先级: CLI 参数 > config_cn.json > config.json > 内置现场原值):
    脚本同目录若存在 config_cn.json (大陆映射) 会追加一组 "CN-映射" 检测,
    存在 config.json (现场原值) 则作为 "MY-直连" 组, 便于对照。

依赖:
    基础 TCP/HTTP 检测: 仅 Python 3.8+ 标准库。
    增强检测 (可选): pip install oracledb paramiko
      - 无 oracledb  -> 跳过 Oracle 真实登录 (仍做 TCP 探测)
      - 无 paramiko  -> 跳过 SSH 真实登录 (仍做 TCP 探测)

输出:
    控制台摘要 + 同目录 cn_conn_report_<时间戳>.txt (UTF-8 完整报告, 可直接发回)。

安全:
    密码沿用工具的 ENC1 混淆 (XOR+base64, 与 dunning_tool/config_loader.py 同款);
    报告中密码一律脱敏为 ***len=N***, 不会明文出现。
"""

import argparse
import base64
import json
import os
import platform
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from urllib.parse import urlsplit

SCRIPT_VERSION = "1.0"

# 与 dunning_tool/config_loader.py 完全一致的 ENC1 混淆参数
_XOR_KEY = b"DunningTool_v4::config::obfuscation::v1"

# 内置默认目标 = 马来现场原值 (MY 直连)。
# 若脚本同目录存在 config.json / config_cn.json, 对应组会被文件内容覆盖。
DEFAULTS = {
    "db": {
        "host": "YOUR_DB_HOST",
        "port": 11521,
        "service_name": "cc",
        "user": "cc",
        "password": "CHANGE_ME",
    },
    "ssh": {
        "host": "YOUR_SSH_HOST",
        "port": 22,
        "username": "CHANGE_ME",
        "password": "CHANGE_ME",
    },
    "api": {
        "base_url": "http://YOUR_API_HOST:7000",
    },
}


# ----------------------------------------------------------------------
# ENC1
# ----------------------------------------------------------------------
def enc1_decrypt(value):
    """Decode 'ENC1:<b64-xor>' -> plain; plain strings pass through."""
    if isinstance(value, str) and value.startswith("ENC1:"):
        raw = base64.b64decode(value[len("ENC1:"):].encode("ascii"))
        return bytes(b ^ _XOR_KEY[i % len(_XOR_KEY)]
                     for i, b in enumerate(raw)).decode("utf-8")
    return value


def mask_secret(value):
    """Masked representation for reports - never leak the plain secret."""
    if value is None or value == "":
        return "(empty)"
    try:
        plain = enc1_decrypt(value)
    except Exception:
        plain = value
    return "***len=%d***" % len(str(plain))


# ----------------------------------------------------------------------
# config handling
# ----------------------------------------------------------------------
def load_config_file(path):
    """Merge a config*.json over DEFAULTS; missing keys keep defaults."""
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    out = {}
    for section in ("db", "ssh", "api"):
        merged = dict(DEFAULTS.get(section, {}))
        user_section = data.get(section)
        if isinstance(user_section, dict):
            merged.update({k: v for k, v in user_section.items() if v is not None})
        out[section] = merged
    return out


def build_profiles(args):
    """Return [(label, cfg_dict), ...] per the priority rules in the docstring."""
    here = os.path.dirname(os.path.abspath(__file__))   # tools/
    root = os.path.dirname(here)                          # project root
    profiles = []

    cfg_json = args.config or os.path.join(root, "config.json")
    if args.config:
        profiles.append(("CLI 指定配置 %s" % os.path.basename(args.config),
                         load_config_file(args.config)))
    elif os.path.exists(cfg_json):
        profiles.append(("MY-直连 (读取 config.json)", load_config_file(cfg_json)))
    else:
        profiles.append(("MY-直连 (内置现场原值)",
                         json.loads(json.dumps(DEFAULTS))))

    cfg_cn = os.path.join(root, "config_cn.json")
    cli_given = any([args.db_host, args.ssh_host, args.api, args.db_port,
                     args.ssh_port])
    if args.config:
        pass  # explicit config already added as its own profile
    elif os.path.exists(cfg_cn) or cli_given:
        cn = json.loads(json.dumps(DEFAULTS))
        if os.path.exists(cfg_cn):
            cn = load_config_file(cfg_cn)
        if args.db_host:
            cn["db"]["host"] = args.db_host
        if args.db_port:
            cn["db"]["port"] = args.db_port
        if args.ssh_host:
            cn["ssh"]["host"] = args.ssh_host
        if args.ssh_port:
            cn["ssh"]["port"] = args.ssh_port
        if args.api:
            cn["api"]["base_url"] = args.api
        profiles.append(("CN-映射 (config_cn.json / CLI 覆盖)", cn))
    return profiles


# ----------------------------------------------------------------------
# probes
# ----------------------------------------------------------------------
def tcp_probe(host, port, timeout, retries):
    """TCP connect test. Distinguishes timeout(filtered) vs refused(closed)."""
    res = {"ok": False, "ms": None, "local_ip": None, "err": "", "kind": ""}
    last = None
    for attempt in range(1, retries + 1):
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        t0 = time.perf_counter()
        try:
            sock.connect((host, int(port)))
            res["ms"] = (time.perf_counter() - t0) * 1000.0
            res["local_ip"] = sock.getsockname()[0]
            res["ok"] = True
            return res
        except OSError as exc:
            last = exc
        finally:
            try:
                sock.close()
            except Exception:
                pass
        if attempt < retries:
            time.sleep(1)
    errno = getattr(last, "errno", None)
    res["err"] = "%s (errno=%s)" % (last.strerror or repr(last), errno)
    if isinstance(last, (socket.timeout, TimeoutError)) or errno in (10060,):
        res["kind"] = "timeout-被防火墙丢弃/映射未建立/源IP未放行"
    elif errno in (10061, 111, 146):
        res["kind"] = "refused-端口未监听或映射目标端口配错"
    else:
        res["kind"] = "error-%s" % errno
    return res


def probe_oracle(cfg, timeout):
    """Real login via python-oracledb (thin) or cx_Oracle if installed."""
    ora = None
    try:
        import oracledb as ora  # noqa: F811
    except ImportError:
        try:
            import cx_Oracle as ora  # noqa: F811
        except ImportError:
            return ["[SKIP] Oracle 真实登录: 未安装 oracledb (pip install oracledb), "
                    "仅完成 TCP 层探测"]
    host = cfg["host"]
    port = int(cfg["port"])
    dsn = ora.makedsn(host, port, service_name=cfg.get("service_name", "cc"))
    password = enc1_decrypt(cfg.get("password", ""))
    try:
        try:
            conn = ora.connect(user=cfg.get("user", "cc"), password=password,
                               dsn=dsn, tcp_connect_timeout=timeout)
        except TypeError:
            conn = ora.connect(user=cfg.get("user", "cc"), password=password,
                               dsn=dsn)  # older driver: no tcp timeout param
        cur = conn.cursor()
        cur.execute("SELECT SYS_CONTEXT('USERENV','SERVER_HOST'),"
                    "SYS_CONTEXT('USERENV','IP_ADDRESS') FROM DUAL")
        row = cur.fetchone()
        cur.close()
        conn.close()
        return ["[OK] Oracle 真实登录成功: user=%s@%s:%d/%s" %
                (cfg.get("user", "cc"), host, port, cfg.get("service_name", "cc")),
                "      应答数据库: SERVER_HOST=%s IP=%s" % (row[0], row[1])]
    except Exception as exc:
        msg = str(exc).replace("\n", " ")
        hint = ""
        code = ""
        m = re.search(r"ORA-(\d{5})", msg)
        if m:
            code = m.group(0)
        if code in ("ORA-12535", "ORA-12170", "ORA-12520", "ORA-12537"):
            hint = ("      提示: TCP 通但监听握手失败 -> 常见为监听器会话重定向"
                    "(NAT 映射只转了 11521, redirect 的端口没转), 需 DBA 侧处理")
        elif code == "ORA-01017":
            hint = "      提示: 网络已通, 用户名/密码错误"
        return ["[FAIL] Oracle 真实登录失败: %s" % msg, hint] if hint else \
               ["[FAIL] Oracle 真实登录失败: %s" % msg]


def probe_ssh(cfg, timeout):
    """Real SSH login via paramiko if installed; echo test command."""
    try:
        import paramiko
    except ImportError:
        return ["[SKIP] SSH 真实登录: 未安装 paramiko (pip install paramiko), "
                "仅完成 TCP 层探测"]
    host = cfg["host"]
    port = int(cfg.get("port", 22))
    password = enc1_decrypt(cfg.get("password", ""))
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(hostname=host, port=port,
                       username=cfg.get("username", ""),
                       password=password,
                       timeout=timeout,
                       banner_timeout=timeout,
                       auth_timeout=timeout * 2,
                       look_for_keys=False, allow_agent=False)
        _stdin, stdout, _stderr = client.exec_command("echo conn_ok", timeout=10)
        out = stdout.read().decode("utf-8", "replace").strip()
        client.close()
        if "conn_ok" in out:
            return ["[OK] SSH 真实登录成功: %s@%s:%d (exec echo 通)" %
                    (cfg.get("username", ""), host, port)]
        return ["[FAIL] SSH 登录成功但 exec 异常, 输出: %r" % out[:100]]
    except paramiko.AuthenticationException:
        return ["[FAIL] SSH 认证失败 (账号/密码错, 或落地的是堡垒机需交互认证): %s@%s:%d"
                % (cfg.get("username", ""), host, port)]
    except Exception as exc:
        try:
            client.close()
        except Exception:
            pass
        return ["[FAIL] SSH 连接失败: %s" % str(exc).replace("\n", " ")]


def probe_http(base_url, timeout):
    """GET {base}/ - any HTTP status proves the HTTP layer is reachable.

    Deliberately NOT calling /jobservermgr/api/triggerJob so no job is fired.
    """
    base = str(base_url).rstrip("/")
    url = base + "/"
    req = urllib.request.Request(url, headers={"User-Agent": "cn-conn-check/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return ["[OK] HTTP 服务可达: GET %s -> HTTP %d"
                    % (url, resp.status_code)]
    except urllib.error.HTTPError as exc:
        return ["[OK] HTTP 服务可达: GET %s -> HTTP %d (错误码属正常, 证明服务在)"
                % (url, exc.code)]
    except Exception as exc:
        reason = getattr(exc, "reason", exc)
        return ["[FAIL] HTTP 不可达: GET %s -> %s" % (url, reason)]


# ----------------------------------------------------------------------
# host info helpers
# ----------------------------------------------------------------------
def local_ipv4s():
    ips = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return sorted(ips)


def route_local_ip(host):
    """Local source IP the OS would use to reach host (no packets sent)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((host, 9))
        return sock.getsockname()[0]
    except OSError:
        return "?"
    finally:
        try:
            sock.close()
        except Exception:
            pass


def default_gateway():
    if platform.system().lower().startswith("win"):
        try:
            out = subprocess.run(["ipconfig"], capture_output=True,
                                 timeout=10).stdout.decode("mbcs", "replace")
            gws = re.findall(r"Default Gateway[^\n:]*:\s*(\S+)", out)
            gws = [g for g in gws if g and g != "::"]
            if gws:
                return ", ".join(sorted(set(gws)))
        except Exception:
            pass
        return "?"
    for cmd in (["ip", "route", "show", "default"],
                ["route", "-n"]):
        try:
            out = subprocess.run(cmd, capture_output=True, timeout=10)
            text = out.stdout.decode("utf-8", "replace")
            m = re.search(r"default\s+via\s+(\S+)", text) or \
                re.search(r"^0\.0\.0\.0\s+\S+\s+(\S+)", text, re.M)
            if m:
                return m.group(1)
        except Exception:
            continue
    return "?"


def decode_bytes(raw):
    for enc in ("utf-8", "mbcs", "gbk"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")


def traceroute(host, max_hops=10):
    """Best-effort route trace; raw output trimmed into the report."""
    if platform.system().lower().startswith("win"):
        cmd = ["tracert", "-d", "-h", str(max_hops), "-w", "800", host]
    else:
        cmd = ["traceroute", "-n", "-m", str(max_hops), "-w", "1", host]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=120)
        text = decode_bytes(proc.stdout)
        lines = [ln for ln in text.splitlines() if ln.strip()]
        return lines[: max_hops + 6]
    except FileNotFoundError:
        try:
            proc = subprocess.run(["tracepath", "-m", str(max_hops), host],
                                  capture_output=True, timeout=120)
            return decode_bytes(proc.stdout).splitlines()[: max_hops + 6]
        except Exception as exc:
            return ["(traceroute 不可用: %s)" % exc]
    except subprocess.TimeoutExpired:
        return ["(traceroute 超时, 已截断)"]
    except Exception as exc:
        return ["(traceroute 失败: %s)" % exc]


# ----------------------------------------------------------------------
# report sink
# ----------------------------------------------------------------------
class Report:
    def __init__(self, path):
        self.path = path
        self.lines = []

    def emit(self, text=""):
        self.lines.append(text)
        try:
            print(text)
        except UnicodeEncodeError:
            print(text.encode("ascii", "replace").decode("ascii"))

    def flush(self):
        with open(self.path, "w", encoding="utf-8") as fh:
            fh.write("\n".join(self.lines) + "\n")


# ----------------------------------------------------------------------
# main
# ----------------------------------------------------------------------
def run_profile(label, cfg, rep, args, traced_hosts):
    rep.emit("=" * 72)
    rep.emit("【检测组】%s" % label)
    rep.emit("-" * 72)
    db, ssh, api = cfg["db"], cfg["ssh"], cfg["api"]
    rep.emit("目标: db=%s:%s/%s | ssh=%s:%s | api=%s" %
             (db["host"], db["port"], db.get("service_name", "cc"),
              ssh["host"], ssh.get("port", 22), api.get("base_url", "?")))
    rep.emit("凭据: db.user=%s db.password=%s | ssh.user=%s ssh.password=%s" %
             (db.get("user", "cc"), mask_secret(db.get("password")),
              ssh.get("username", ""), mask_secret(ssh.get("password"))))
    rep.emit("本机出口IP(路由到各目标): db->%s ssh->%s api->%s" %
             (route_local_ip(db["host"]), route_local_ip(ssh["host"]),
              route_local_ip(urlsplit(api["base_url"]).hostname or ssh["host"])))
    rep.emit()

    results = {}
    # --- 1) TCP 三通道 ---
    for key, host, port, desc in (
            ("db", db["host"], db["port"], "Oracle DB"),
            ("ssh", ssh["host"], ssh.get("port", 22), "SSH"),
            ("api", urlsplit(api["base_url"]).hostname or ssh["host"],
             urlsplit(api["base_url"]).port or
             (443 if urlsplit(api["base_url"]).scheme == "https" else 80),
             "HTTP API")):
        rep.emit("[1-TCP] %s %s:%s ..." % (desc, host, port))
        r = tcp_probe(host, port, args.timeout, args.retries)
        results[key] = r
        if r["ok"]:
            rep.emit("        通 (耗时 %.0f ms, 本地出口 %s)" %
                     (r["ms"], r["local_ip"]))
        else:
            rep.emit("        不通 -> %s" % r["err"])
            rep.emit("        判定: %s" % r["kind"])
    rep.emit()

    # --- 2) 真实登录 (可选) ---
    if not args.no_auth:
        rep.emit("[2-DB ] Oracle 真实登录 ...")
        for ln in probe_oracle(db, args.timeout):
            rep.emit("        " + ln)
        rep.emit("[3-SSH] SSH 真实登录 ...")
        for ln in probe_ssh(ssh, args.timeout):
            rep.emit("        " + ln)
        rep.emit("[4-HTTP] GET %s/ ..." %
                 str(api.get("base_url", "")).rstrip("/"))
        for ln in probe_http(api.get("base_url", ""), args.timeout):
            rep.emit("        " + ln)
        rep.emit()

    # --- 3) 路由追踪 (每个唯一 host 一次) ---
    if not args.no_trace:
        for host in dict.fromkeys([db["host"], ssh["host"]]):
            if host in traced_hosts:
                continue
            traced_hosts.add(host)
            rep.emit("[5-TRACE] 到 %s 的路由 (前 %d 跳):" % (host, args.hops))
            for ln in traceroute(host, args.hops):
                rep.emit("    " + ln)
            rep.emit()

    return results


def tunnel_command(cfg):
    db, ssh, api = cfg["db"], cfg["ssh"], cfg["api"]
    api_host = urlsplit(api["base_url"]).hostname or ssh["host"]
    api_port = urlsplit(api["base_url"]).port or 7000
    return ("ssh -N -L 11521:%s:%s -L 7000:%s:%s -L 22022:%s:%s  %s@%s -p %s" %
            (db["host"], db["port"], api_host, api_port,
             ssh["host"], ssh.get("port", 22),
             ssh.get("username", "cvbsjob"), ssh["host"], ssh.get("port", 22)))


def write_conclusion(rep, label, cfg, results):
    rep.emit("-" * 72)
    rep.emit("【结论】%s" % label)
    ok_all = all(r["ok"] for r in results.values())
    if ok_all:
        rep.emit("  三条 TCP 全通。可直接把该组 host/port 写进 config.json 使用;")
        rep.emit("  若真实登录项有 FAIL/SKIP, 按其提示单独处理。")
        return
    only_ssh = results["ssh"]["ok"] and not results["db"]["ok"] \
        and not results["api"]["ok"]
    all_timeout = all((not r["ok"]) and r["kind"].startswith("timeout")
                      for r in results.values())
    any_refused = any(r["kind"].startswith("refused") for r in results.values())
    if all_timeout:
        rep.emit("  全部超时: 大陆侧没有到该地址的路由/映射未建立, 或源IP未在马来侧白名单。")
        rep.emit("  下一步: 向网络组确认映射是否已建立 + 报备本机出口IP。")
    elif only_ssh:
        rep.emit("  仅 SSH(22) 通, DB/API 不通: 映射只开了 22。")
        rep.emit("  方案A(推荐, 免开端口): SSH 隧道, 在大陆机器执行:")
        rep.emit("      %s" % tunnel_command(cfg))
        rep.emit("    然后 config.json 三段全指回环: db.host=127.0.0.1,")
        rep.emit("    api.base_url=http://127.0.0.1:7000, ssh.host=127.0.0.1 port=22022")
        rep.emit("  方案B: 让网络组补映射 11521/tcp 和 7000/tcp 两条 TCP 转发。")
    elif any_refused:
        rep.emit("  有端口 refused: 该映射端口上没有服务在听 -> 映射目标端口配错,")
        rep.emit("  或服务未监听。把本报告发网络组核对映射表 (协议必须 TCP 透传)。")
    else:
        rep.emit("  部分通道不通, 见上方逐项判定。")
    rep.emit()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="大陆机器 -> 马来 BOSS 三通道连通性自检 (v%s)" % SCRIPT_VERSION)
    parser.add_argument("--config", help="指定 config*.json 路径 (默认自动发现)")
    parser.add_argument("--db-host"), parser.add_argument("--db-port", type=int)
    parser.add_argument("--ssh-host"), parser.add_argument("--ssh-port", type=int)
    parser.add_argument("--api", help="如 http://1.2.3.4:7000")
    parser.add_argument("--timeout", type=int, default=8, help="单次连接超时秒数")
    parser.add_argument("--retries", type=int, default=2, help="每端口尝试次数")
    parser.add_argument("--hops", type=int, default=10, help="tracert 最大跳数")
    parser.add_argument("--no-trace", action="store_true", help="跳过路由追踪")
    parser.add_argument("--no-auth", action="store_true",
                        help="跳过真实登录 (只测 TCP/HTTP)")
    args = parser.parse_args(argv)

    try:
        sys.stdout.reconfigure(errors="replace")
    except Exception:
        pass

    here = os.path.dirname(os.path.abspath(__file__))   # tools/
    root = os.path.dirname(here)                          # project root
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    rep = Report(os.path.join(root, "cn_conn_report_%s.txt" % stamp))

    rep.emit("CN -> MY BOSS 连通性诊断报告  (check_cn_conn.py v%s)" % SCRIPT_VERSION)
    rep.emit("时间: %s" % datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    rep.emit("主机: %s | 系统: %s | Python: %s" %
             (platform.node(), platform.platform(),
              platform.python_version()))
    rep.emit("本机 IPv4: %s" % (", ".join(local_ipv4s()) or "?"))
    rep.emit("默认网关: %s" % default_gateway())
    rep.emit()

    profiles = build_profiles(args)
    traced = set()
    last = None
    for label, cfg in profiles:
        last = (label, cfg)
        results = run_profile(label, cfg, rep, args, traced)
        write_conclusion(rep, label, cfg, results)

    rep.emit("=" * 72)
    rep.emit("结束。请把本文件 (%s) 完整发回。" % os.path.basename(rep.path))

    rep.flush()
    print()
    print("报告已写入: %s" % rep.path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
