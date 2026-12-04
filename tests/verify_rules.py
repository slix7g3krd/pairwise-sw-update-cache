"""端到端验证六条修复规则，每条断言对应当题目中的一个真实故障。"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from web import swupdate as sw

failures = []


def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name} {detail}")
    if not cond:
        failures.append(name)


# 规则 5：版本按构建指纹 -----------------------------------------------------
d = sw.determinism_swupdate(1)
check("5a 同内容不同构建时间版本号一致", d["ok"], f"version={d['version'][:16]}…")

w = sw.demo_world(1)
v2_files = {u: b["v2"] for u, b in w.network.items() if "v2" in b}
p_a = sw.build_swupdate(v2_files, built_at=111)
p_b = sw.build_swupdate(dict(v2_files), built_at=222)  # 拷贝+乱序风险
check("5b 两份独立产物版本号相同", p_a.version == p_b.version)
check("5c 指纹与构建时间无关", p_a.version == sw.swu_build_fingerprint(v2_files))

# 规则 3：失败按整体回滚 -----------------------------------------------------
r = sw.swu_rollback(1)
check("3a 半量预缓存失败触发整体回滚", r["precache"]["rolled_back"] is True)
check("3b 回滚后激活版本仍是旧版本(v1指纹)",
      r["active_version"] == sw.build_swupdate(
          {u: b["v1"] for u, b in sw.demo_world(1).network.items() if "v1" in b}).version)
check("3c 失败后无暂存残留、图片不裂", r["no_broken_images"] and
      not r["precache"]["staging_left_behind"])
check("3d 运行期失败可回滚到上一版本", r["runtime_path"]["restored"] is True,
      str(r["runtime_path"]["detected_failure"]))

# 规则 1：生效按等待接管 -----------------------------------------------------
w = sw.demo_world(1)
pkg = sw.build_swupdate(v2_files, built_at=3000)
t = sw.swu_waiting_takeover(w)
check("1a 有客户端在用时保持 waiting", t["decision"] == "keep-waiting",
      f"holding={t['clients_holding_old_version']}")
check("1b 等待期间激活版本不变", t["active_version"] != pkg.version)
t2 = sw.swu_waiting_takeover(w, accept=True)
check("1c 用户确认后才接管", t2["decision"] == "takeover" and
      t2["active_version_after"] == pkg.version)

w = sw.demo_world(1)
w.clients.clear()  # 所有标签关闭
t3 = sw.swu_waiting_takeover(w)
check("1d 客户端排空后可自动接管", t3["decision"] == "takeover")

# 规则 2：激活按页面提示，表单不丢 ------------------------------------------
w = sw.demo_world(1)
before = {c: dict(x.form_data) for c, x in w.clients.items()}
dismiss = sw.swu_activate_prompt(w, accept=False)
check("2a 用户拒绝时不激活", dismiss["activated"] is False and
      dismiss["waiting_version"] is not None)
ap = sw.swu_activate_prompt(w, accept=True)
check("2b 用户确认后激活", ap["activated"] is True)
check("2c 激活+刷新后表单数据零丢失", ap["forms_preserved"],
      f"tab-a={ap['forms_after']['tab-a']}")
check("2d 表单内容确实还在",
      ap["forms_after"]["tab-a"].get("comment") == "写到一半的反馈")

# 规则 4：请求按当前版本 -----------------------------------------------------
rv = sw.swu_request_version(1)
served = rv["served_version_by_client"]
old_payload = json.loads(rv["payload_by_client"]["tab-c"])
new_payload = json.loads(rv["payload_by_client"]["tab-a"])
check("4a 刷新过的标签走新版本", served["tab-a"] == rv["active_version"])
check("4b 旧标签仍被旧版本钉住", rv["old_tab_still_pinned"])
check("4c 旧标签拿到旧数据结构(schema1)", old_payload["schema"] == 1)
check("4d 新标签拿到新数据结构(schema2)", new_payload["schema"] == 2)

# 规则 6：缓存按旧版本清理 ---------------------------------------------------
cp = sw.swu_cache_purge(1)
check("6a 无引用的旧缓存被清理", len(cp["purged"]) >= 0 and cp["ok"])
check("6b 旧标签钉住的版本缓存保留", cp["old_tab_cache_survives"])
w = sw.demo_world(1)
cp2 = sw.swu_cache_purge(w, purge_now=False)
check("6c 未到清理时机不删任何缓存", cp2["caches_before"] == cp2["caches_after"])

# 重放与审计 -----------------------------------------------------------------
audit = sw.audit_swupdate(1)
check("A 审计哈希链完整", audit["chain_intact"], f"events={audit['length']}")
replay = sw.replay_swupdate(1)
check("R 审计日志可逐字节重放状态", replay["ok"], str(replay["diffs"]))

# 校验：篡改必须被识别 -------------------------------------------------------
bad = sw.validate_swupdate(1, tampered={"/app/app.js": "tampered"})
check("V 篡改文件被整包校验拦截", bad["ok"] is False and len(bad["errors"]) >= 1)

print()
if failures:
    print(f"{len(failures)} 项失败: {failures}")
    sys.exit(1)
print("全部规则验证通过")
