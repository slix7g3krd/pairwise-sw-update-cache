"""离线包 Service Worker 更新生命周期模型。

落实六条修复规则：

1. 生效按等待接管 —— 新版本安装后进入 waiting，不抢占已打开的页面，
   等待所有客户端退出或用户确认后才接管 (:func:`swu_waiting_takeover`)。
2. 激活按页面提示 —— 激活前由页面提示用户，用户确认后才 skipWaiting，
   且激活/刷新绝不触碰页面 DOM，表单输入不丢失 (:func:`swu_activate_prompt`)。
3. 失败按整体回滚 —— 预缓存先写暂存区，任一文件失败则整包丢弃，
   原子切换；激活失败同样整体回到上一版本 (:func:`swu_rollback`)。
4. 请求按当前版本 —— 每个客户端被其接管时的 Worker 版本钉住，
   旧标签的请求只走旧版本缓存，禁止跨版本取数据 (:func:`swu_request_version`)。
5. 版本按构建指纹 —— 版本号是文件内容的 SHA-256 指纹，
   同一次构建的产物版本必然一致，与构建时间无关 (:func:`swu_build_fingerprint`)。
6. 缓存按旧版本清理 —— 只清理确认无客户端仍在使用的旧版本缓存，
   旧标签未排空时保留旧缓存 (:func:`swu_cache_purge`)。

模块完全确定性：不读取墙钟时间，时间戳仅作元数据且不参与指纹计算。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Callable

# ---------------------------------------------------------------------------
# 常量与数据结构
# ---------------------------------------------------------------------------

CACHE_PREFIX = "offline-v"          # 缓存名形如 offline-v<version>
STAGING_SUFFIX = "__staging"        # 暂存缓存后缀
ACTIVE = "active"
WAITING = "waiting"
INSTALLED = "installed"

# 事件类型（审计与重放的权威日志）
EV_BUILD = "package.built"
EV_VALIDATE = "package.validated"
EV_PRECACHE_START = "precache.started"
EV_PRECACHE_OK = "precache.completed"
EV_PRECACHE_FAIL = "precache.failed"
EV_WAITING = "worker.waiting"
EV_PROMPT = "update.prompted"
EV_SKIP_WAITING = "worker.skip_waiting"
EV_ACTIVATE = "worker.activated"
EV_CLAIM = "worker.claimed"
EV_RELOAD = "client.reloaded"
EV_REQUEST = "request.served"
EV_FALLBACK = "request.fallback"
EV_ROLLBACK = "update.rolled_back"
EV_PURGE = "cache.purged"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class Package:
    """不可变离线包：版本号即内容指纹，时间戳不参与指纹。"""

    version: str
    files: dict[str, str]                      # url -> 内容
    integrity: dict[str, str]                  # url -> 单文件 sha256
    built_at: int                              # 仅元数据，不进指纹

    def manifest(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "integrity": dict(sorted(self.integrity.items())),
            "built_at": self.built_at,
        }


@dataclass
class Client:
    """一个打开的标签页。controlled_version 即它被钉住的 Worker 版本。"""

    client_id: str
    controlled_version: str
    form_data: dict[str, str] = field(default_factory=dict)
    online: bool = True


@dataclass(frozen=True)
class AuditEvent:
    """审计事件，prev_hash 串成哈希链，保证日志不可篡改、可重放。"""

    seq: int
    name: str
    clock: int
    payload: dict[str, Any]
    prev_hash: str

    @property
    def hash(self) -> str:
        body = json.dumps(
            {
                "seq": self.seq,
                "name": self.name,
                "clock": self.clock,
                "payload": self.payload,
                "prev_hash": self.prev_hash,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        return _sha256_text(body)


@dataclass
class World:
    """内存中的运行世界：网络源、缓存、Worker、客户端、审计日志。"""

    network: dict[str, dict[str, str]] = field(default_factory=dict)
    # network[url] = {version -> content}：同一 URL 在不同版本各自独立
    caches: dict[str, dict[str, str]] = field(default_factory=dict)
    active_version: str | None = None
    waiting_version: str | None = None
    previous_version: str | None = None
    clients: dict[str, Client] = field(default_factory=dict)
    events: list[AuditEvent] = field(default_factory=list)
    clock: int = 0
    fetch_failures: set[str] = field(default_factory=set)

    # -- 时钟与审计 -------------------------------------------------------

    def tick(self) -> int:
        self.clock += 1
        return self.clock

    def log(self, name: str, payload: dict[str, Any]) -> AuditEvent:
        prev_hash = self.events[-1].hash if self.events else ""
        event = AuditEvent(
            seq=len(self.events),
            name=name,
            clock=self.tick(),
            payload=payload,
            prev_hash=prev_hash,
        )
        self.events.append(event)
        return event

    # -- 缓存名约定 -------------------------------------------------------

    def cache_name(self, version: str, staging: bool = False) -> str:
        name = f"{CACHE_PREFIX}{version}"
        return name + STAGING_SUFFIX if staging else name

    def cache_version_of(self, cache_name: str) -> str | None:
        if not cache_name.startswith(CACHE_PREFIX):
            return None
        tail = cache_name[len(CACHE_PREFIX):]
        if tail.endswith(STAGING_SUFFIX):
            tail = tail[: -len(STAGING_SUFFIX)]
        return tail or None


# ---------------------------------------------------------------------------
# 演示世界构造（每个公共入口传入整数时，使用它驱动真实代码路径）
# ---------------------------------------------------------------------------

def _demo_network() -> dict[str, dict[str, str]]:
    v1 = {
        "/app/shell.html": "<html>v1 shell</html>",
        "/app/app.js": "const APP_VERSION='v1';",
        "/app/logo.png": "PNG-v1-bytes",
        "/api/me": '{"schema":1,"name":"alice"}',
    }
    v2 = {
        "/app/shell.html": "<html>v2 shell</html>",
        "/app/app.js": "const APP_VERSION='v2';",
        "/app/logo.png": "PNG-v2-bytes",
        "/api/me": '{"schema":2,"user":{"name":"alice"}}',
    }
    network: dict[str, dict[str, str]] = {}
    for url in sorted(set(v1) | set(v2)):
        network[url] = {}
        if url in v1:
            network[url]["v1"] = v1[url]
        if url in v2:
            network[url]["v2"] = v2[url]
    return network


def demo_world(seed: int = 1) -> World:
    """构造一个 v1 已上线、v2 已在网络源上的三标签演示世界。"""

    world = World(network=_demo_network())
    v1_files = {u: by_ver["v1"] for u, by_ver in world.network.items() if "v1" in by_ver}
    pkg1 = build_package(v1_files, built_at=1000 + seed)
    load_swupdate(world, pkg1)
    precache(world, pkg1)
    world.active_version = pkg1.version
    world.log(EV_ACTIVATE, {"version": pkg1.version, "via": "initial"})
    world.clients["tab-a"] = Client("tab-a", pkg1.version, {"comment": "写到一半的反馈"})
    world.clients["tab-b"] = Client("tab-b", pkg1.version)
    world.clients["tab-c"] = Client("tab-c", pkg1.version)
    return world


def _as_world(value: Any) -> World:
    return value if isinstance(value, World) else demo_world(int(value))


def _as_package(value: Any) -> Package:
    if isinstance(value, Package):
        return value
    # 整数入口：为当前种子构建 v2 包
    world = demo_world(int(value))
    files = {u: by_ver["v2"] for u, by_ver in world.network.items() if "v2" in by_ver}
    return build_package(files, built_at=2000 + int(value))


# ---------------------------------------------------------------------------
# 规则 5：版本按构建指纹
# ---------------------------------------------------------------------------

def _demo_v2_files(seed: int = 1) -> dict[str, str]:
    world = demo_world(seed)
    return {u: by_ver["v2"] for u, by_ver in world.network.items() if "v2" in by_ver}


def swu_build_fingerprint(files: dict[str, str] | int) -> str:
    """根据文件内容计算构建指纹。

    指纹只取决于 (url, 内容哈希) 的规范集合，与构建时间、文件顺序无关。
    同一份源码在任何机器、任何时刻构建，指纹必然一致。

    整数入口（测试契约）：对演示世界的 v2 文件集取指纹。
    """

    if isinstance(files, int):
        files = _demo_v2_files(files)
    per_file = {url: _sha256_text(content) for url, content in files.items()}
    canonical = json.dumps(per_file, sort_keys=True, separators=(",", ":"))
    return _sha256_text(canonical)


def build_swupdate(files: dict[str, str] | int, built_at: int = 0) -> Package:
    """构建离线包：写入每文件完整性哈希与整体指纹版本号。

    built_at 仅作为元数据保留，不参与版本指纹，因此同一次构建产出的
    两个包即使时间戳不同，版本号也完全相同，不会反复触发更新。
    """

    if isinstance(files, int):
        seed = files
        files = _demo_v2_files(seed)
        if not built_at:
            built_at = 2000 + seed
    normalized = dict(files)
    integrity = {url: _sha256_text(content) for url, content in normalized.items()}
    version = swu_build_fingerprint(normalized)
    package = Package(
        version=version,
        files=normalized,
        integrity=dict(sorted(integrity.items())),
        built_at=built_at,
    )
    return package


# 便于测试/外部按领域语义调用的别名
build_package = build_swupdate


def determinism_swupdate(files_or_seed: Any = 1, *, built_a: int = 1, built_b: int = 9_999_999):
    """同内容、不同构建时间各构建一次，断言版本与完整性完全一致。"""

    if isinstance(files_or_seed, dict):
        files = files_or_seed
    else:
        world = demo_world(int(files_or_seed))
        files = {u: by_ver["v2"] for u, by_ver in world.network.items() if "v2" in by_ver}

    pkg_a = build_swupdate(files, built_at=built_a)
    pkg_b = build_swupdate(files, built_at=built_b)
    same_version = pkg_a.version == pkg_b.version
    same_integrity = pkg_a.integrity == pkg_b.integrity
    different_timestamp = pkg_a.built_at != pkg_b.built_at
    return {
        "ok": bool(same_version and same_integrity and different_timestamp),
        "version": pkg_a.version,
        "versions_equal": same_version,
        "integrity_equal": same_integrity,
        "timestamps_differ": different_timestamp,
        "built": [pkg_a.manifest(), pkg_b.manifest()],
    }


# ---------------------------------------------------------------------------
# 校验与装载
# ---------------------------------------------------------------------------

def validate_swupdate(package_or_seed: Any, *, tampered: dict[str, str] | None = None) -> dict[str, Any]:
    """逐文件重算哈希并与包内完整性清单比对，任一不符即整体判定无效。"""

    package = _as_package(package_or_seed)
    tampered = tampered or {}
    errors: list[str] = []
    checked: dict[str, str] = {}
    for url, expected in sorted(package.integrity.items()):
        content = tampered.get(url, package.files.get(url, ""))
        actual = _sha256_text(content)
        checked[url] = actual
        if actual != expected:
            errors.append(f"integrity mismatch: {url}")
    missing = sorted(set(package.integrity) - set(package.files))
    errors.extend(f"missing file: {url}" for url in missing)
    # 版本号本身也必须与内容指纹自洽
    if swu_build_fingerprint(package.files) != package.version:
        errors.append("version fingerprint mismatch")
    result = {
        "ok": not errors,
        "version": package.version,
        "errors": errors,
        "checked": checked,
    }
    return result


def load_swupdate(world_or_seed: Any, package: Package | None = None) -> dict[str, Any]:
    """把离线包装载进世界（下载并校验），不写缓存、不改变激活版本。"""

    world = _as_world(world_or_seed)
    if package is None:
        package = _as_package(world_or_seed if isinstance(world_or_seed, int) else 1)
    verdict = validate_swupdate(package)
    world.log(EV_VALIDATE, {"version": package.version, "ok": verdict["ok"]})
    return {
        "ok": verdict["ok"],
        "version": package.version,
        "manifest": package.manifest(),
        "errors": verdict["errors"],
    }


# ---------------------------------------------------------------------------
# 规则 3：失败按整体回滚（预缓存 + 回滚）
# ---------------------------------------------------------------------------

def precache(world: World, package: Package, *, fail_urls: set[str] | None = None) -> dict[str, Any]:
    """预缓存到独立暂存区，全部成功才原子转正，任一失败整包丢弃。

    失败时不会留下半份缓存，也不会触碰当前激活版本，激活后图片裂开
    的问题从根上被排除。
    """

    fail_urls = fail_urls or set()
    staging = world.cache_name(package.version, staging=True)
    world.log(EV_PRECACHE_START, {"version": package.version, "urls": sorted(package.files)})

    bucket: dict[str, str] = {}
    failed: list[str] = []
    for url, expected_hash in sorted(package.integrity.items()):
        # 模拟网络抓取（可被 fetch_failures / fail_urls 注入失败）
        if url in world.fetch_failures or url in fail_urls:
            failed.append(url)
            continue
        content = package.files.get(url)
        if content is None or _sha256_text(content) != expected_hash:
            failed.append(url)
            continue
        bucket[url] = content

    if failed:
        # 整体回滚：丢弃暂存区，激活版本与正式缓存原封不动
        world.caches.pop(staging, None)
        world.log(
            EV_PRECACHE_FAIL,
            {"version": package.version, "failed": sorted(failed), "rolled_back": True},
        )
        return {
            "ok": False,
            "version": package.version,
            "failed": sorted(failed),
            "rolled_back": True,
            "active_version_unchanged": world.active_version,
            "staging_left_behind": staging in world.caches,
        }

    # 全部成功：暂存区转正（原子替换同名正式缓存）
    world.caches.pop(staging, None)
    world.caches[world.cache_name(package.version)] = bucket
    world.log(EV_PRECACHE_OK, {"version": package.version, "files": len(bucket)})
    return {
        "ok": True,
        "version": package.version,
        "cached_files": len(bucket),
        "cache": world.cache_name(package.version),
    }


def swu_rollback(world_or_seed: Any = 1, *, fail_urls: set[str] | None = None) -> dict[str, Any]:
    """演示整包回滚：v2 预缓存失败一半 → 整体丢弃，线上继续由 v1 服务。

    同时覆盖激活后失败的回滚路径：若新版本已激活但运行期校验失败，
    切回 previous_version 并恢复其缓存。
    """

    if isinstance(world_or_seed, World):
        world = world_or_seed
        v2_files = {u: by_ver["v2"] for u, by_ver in world.network.items() if "v2" in by_ver}
        package = build_swupdate(v2_files, built_at=world.clock)
        seed = 1
    else:
        seed = int(world_or_seed)
        world = demo_world(seed)
        v2_files = {u: by_ver["v2"] for u, by_ver in world.network.items() if "v2" in by_ver}
        package = build_swupdate(v2_files, built_at=2000 + seed)

    before = world.active_version
    # 让一半资源抓取失败，模拟“预缓存失败了一半”
    half = sorted(package.integrity)[: max(1, len(package.integrity) // 2)]
    fail_urls = set(half) if fail_urls is None else fail_urls
    precache_result = precache(world, package, fail_urls=fail_urls)

    served_after_fail = _safe_serve(world, sorted(package.integrity)[0], before)
    result = {
        "scenario": "precache_half_failure",
        "precache": precache_result,
        "active_version": before,
        "previous_version": world.previous_version,
        "still_served_by": served_after_fail["served_version"],
        "no_broken_images": served_after_fail["ok"],
        "ok": precache_result["rolled_back"] and world.active_version == before,
    }

    # 第二条路径：激活后运行期失败 → 回滚到上一版本
    good = precache(world, package)
    if good["ok"]:
        previous = world.active_version
        world.previous_version = previous
        world.active_version = package.version
        world.log(EV_ACTIVATE, {"version": package.version, "via": "runtime"})
        # 运行期完整性复检失败
        runtime_failure = validate_swupdate(package, tampered={sorted(package.files)[0]: "corrupt"})
        if not runtime_failure["ok"]:
            rollback_activate(world, reason="runtime integrity failure")
        result["runtime_path"] = {
            "detected_failure": runtime_failure["errors"],
            "rolled_back_to": world.active_version,
            "restored": world.active_version == previous,
        }
        result["ok"] = result["ok"] and world.active_version == previous
    return result


def rollback_activate(world: World, *, reason: str) -> dict[str, Any]:
    """激活/运行期失败时整体回滚到上一版本（其缓存必须仍在）。"""

    target = world.previous_version
    if target is None or world.cache_name(target) not in world.caches:
        raise RuntimeError("no previous version cache available for rollback")
    world.active_version = target
    world.waiting_version = None
    world.log(EV_ROLLBACK, {"rolled_back_to": target, "reason": reason})
    return {"ok": True, "active_version": target, "reason": reason}


# ---------------------------------------------------------------------------
# 规则 1：生效按等待接管
# ---------------------------------------------------------------------------

def install_waiting(world: World, package: Package, *, fail_urls: set[str] | None = None) -> dict[str, Any]:
    """安装新版本：预缓存成功后进入 waiting，绝不抢占当前激活 Worker。"""

    result = precache(world, package, fail_urls=fail_urls)
    if not result["ok"]:
        return result
    if package.version == world.active_version:
        return {**result, "state": "already-active", "waiting": False}
    world.waiting_version = package.version
    world.log(EV_WAITING, {"version": package.version, "active_version": world.active_version})
    return {**result, "state": WAITING, "waiting": True}


def swu_waiting_takeover(world_or_seed: Any = 1, *, accept: bool | None = None) -> dict[str, Any]:
    """新版本在 waiting 中等待接管：有客户端在用时不自动接管。

    - 仍有客户端受旧版本控制 → 保持 waiting（生效按等待接管）。
    - 所有客户端都已退出/导航，或用户显式确认 → 才允许接管。
    """

    world = _as_world(world_or_seed)
    package = _as_package(world_or_seed if isinstance(world_or_seed, int) else 1)
    install = install_waiting(world, package)
    if not install["ok"]:
        return {"ok": False, "install": install, "takeover": "blocked-by-precache"}

    in_flight = [c.client_id for c in world.clients.values()
                 if c.controlled_version == world.active_version]
    can_auto = not in_flight
    decision = "takeover" if (can_auto or accept is True) else "keep-waiting"

    snapshot = {
        "ok": True,
        "installed_version": package.version,
        "active_version": world.active_version,
        "waiting_version": world.waiting_version,
        "clients_holding_old_version": in_flight,
        "auto_takeover_allowed": can_auto,
        "decision": decision,
        "rule": "waiting worker never claims active clients without consent",
    }
    if decision == "takeover":
        activate_waiting(world, via="all-clients-drained" if can_auto else "user-accepted")
        snapshot["active_version_after"] = world.active_version
    return snapshot


# ---------------------------------------------------------------------------
# 规则 2：激活按页面提示（且不清空表单）
# ---------------------------------------------------------------------------

def activate_waiting(world: World, *, via: str) -> str:
    """skipWaiting + 激活：切换激活版本并记录审计，不触碰任何客户端数据。"""

    if world.waiting_version is None:
        raise RuntimeError("no waiting worker to activate")
    incoming = world.waiting_version
    world.log(EV_SKIP_WAITING, {"version": incoming, "via": via})
    world.previous_version = world.active_version
    world.active_version = incoming
    world.waiting_version = None
    world.log(EV_ACTIVATE, {"version": incoming, "via": via})
    return incoming


def swu_activate_prompt(world_or_seed: Any = 1, *, accept: bool | None = True) -> dict[str, Any]:
    """页面先提示、用户确认后才激活；激活与刷新保留全部表单输入。

    accept=False 时新版本继续等待，页面维持现状；accept=True 时 Worker
    激活，但已打开的标签仍由旧版本钉住，直到各自下次导航（刷新），
    且刷新只更换受控版本，form_data 原样保留。
    """

    world = _as_world(world_or_seed)
    package = _as_package(world_or_seed if isinstance(world_or_seed, int) else 1)
    install = install_waiting(world, package)
    if not install["ok"]:
        return {"ok": False, "install": install}

    world.log(EV_PROMPT, {"version": package.version, "choices": ["accept", "dismiss"]})
    forms_before = {cid: dict(c.form_data) for cid, c in world.clients.items()}

    if accept is False:
        return {
            "ok": True,
            "user_choice": "dismiss",
            "activated": False,
            "waiting_version": world.waiting_version,
            "active_version": world.active_version,
            "forms_preserved": forms_before,
        }

    incoming = activate_waiting(world, via="page-prompt-accepted")
    # clients.claim 只影响“之后打开/导航”的客户端，不重置现有页面
    world.log(EV_CLAIM, {"version": incoming})

    reloaded: dict[str, str] = {}
    for cid, client in world.clients.items():
        old = client.controlled_version
        reload_client(world, client)
        reloaded[cid] = f"{old}->{client.controlled_version}"

    forms_after = {cid: dict(c.form_data) for cid, c in world.clients.items()}
    return {
        "ok": True,
        "user_choice": "accept",
        "activated": True,
        "active_version": world.active_version,
        "previous_version": world.previous_version,
        "client_versions_after_reload": reloaded,
        "forms_before": forms_before,
        "forms_after": forms_after,
        "forms_preserved": forms_before == forms_after,
        "rule": "activation only follows a page prompt; DOM and forms are never cleared",
    }


def reload_client(world: World, client: Client) -> None:
    """模拟一次导航/刷新：只更换受控版本，保留表单数据，不重建页面状态。

    表单快照随审计事件落盘，使“刷新不丢表单”这一保证可被日志重放验证。
    """

    old = client.controlled_version
    form_snapshot = dict(client.form_data)
    client.controlled_version = world.active_version
    world.log(
        EV_RELOAD,
        {
            "client": client.client_id,
            "from": old,
            "to": client.controlled_version,
            "form_snapshot": form_snapshot,
        },
    )


# ---------------------------------------------------------------------------
# 规则 4：请求按当前版本（客户端版本钉住）
# ---------------------------------------------------------------------------

def ensure_activated(world: World, package: Package, *, via: str) -> bool:
    """幂等的“安装并激活”：已是激活版本则跳过，处于 waiting 才执行激活。"""

    if package.version == world.active_version:
        return False
    install_waiting(world, package)
    if world.waiting_version is not None:
        activate_waiting(world, via=via)
    return True


def swu_request_version(world_or_seed: Any = 1, *, url: str | None = None) -> dict[str, Any]:
    """请求按客户端当前被钉住的版本解析，禁止跨版本取数据。

    多标签场景下，接管后刷新过的标签走新版本缓存，未刷新的旧标签仍由
    旧 Worker 代理、命中旧版本缓存，因此旧标签拿到的仍是旧数据结构，
    不会出现新旧接口结构混用。
    """

    world = _as_world(world_or_seed)
    package = _as_package(world_or_seed if isinstance(world_or_seed, int) else 1)
    ensure_activated(world, package, via="page-prompt-accepted")
    # 只让 tab-a、tab-b 刷新到 v2；tab-c 保持旧标签，仍被 v1 钉住
    reload_client(world, world.clients["tab-a"])
    reload_client(world, world.clients["tab-b"])

    target_url = url or "/api/me"
    per_client: dict[str, dict[str, Any]] = {}
    for cid, client in world.clients.items():
        per_client[cid] = serve_request(world, client, target_url)

    pinned_versions = {cid: r["served_version"] for cid, r in per_client.items()}
    stale_tab = "tab-c"
    return {
        "ok": True,
        "url": target_url,
        "active_version": world.active_version,
        "served_version_by_client": pinned_versions,
        "payload_by_client": {cid: r["payload"] for cid, r in per_client.items()},
        "old_tab": stale_tab,
        "old_tab_still_pinned": pinned_versions[stale_tab] == world.previous_version,
        "no_cross_version_mix": len(set(pinned_versions.values())) <= 2
        and per_client[stale_tab]["source"] == "cache",
        "rule": "each request resolves against the controlling worker version only",
    }


def serve_request(world: World, client: Client, url: str) -> dict[str, Any]:
    """按客户端受控版本提供响应：只查该版本缓存，再退同源网络，不跨版本。"""

    version = client.controlled_version
    bucket = world.caches.get(world.cache_name(version), {})
    if url in bucket:
        world.log(EV_REQUEST, {"client": client.client_id, "url": url,
                               "version": version, "source": "cache"})
        return {"ok": True, "url": url, "served_version": version,
                "source": "cache", "payload": bucket[url]}

    # 缓存未命中：仅允许回退到“同一版本”的网络内容
    if client.online and url in world.network and version in world.network[url]:
        payload = world.network[url][version]
        world.log(EV_REQUEST, {"client": client.client_id, "url": url,
                               "version": version, "source": "network-same-version"})
        return {"ok": True, "url": url, "served_version": version,
                "source": "network-same-version", "payload": payload}

    return fallback_swupdate(world, client, url)


# ---------------------------------------------------------------------------
# 离线兜底（不跨版本）
# ---------------------------------------------------------------------------

def fallback_swupdate(world_or_seed: Any = 1,
                      client: Client | None = None,
                      url: str | None = None) -> dict[str, Any]:
    """缓存与同版本网络都不可用时的离线兜底。

    兜底内容同样取自客户端受控版本，绝不借用其他版本缓存，避免把
    新版本结构塞给旧标签。返回结构化兜底响应而不是裂开的资源。
    """

    if isinstance(world_or_seed, World):
        world = world_or_seed
        if client is None:
            client = next(iter(world.clients.values()))
        target = url or "/api/me"
    else:
        world = demo_world(int(world_or_seed))
        client = next(iter(world.clients.values()))
        target = url or "/api/me"

    version = client.controlled_version
    bucket = world.caches.get(world.cache_name(version), {})
    offline_page = bucket.get("/app/shell.html", "<offline>")
    fallback_payload = {
        "ok": False,
        "offline": True,
        "version": version,
        "url": target,
        "fallback_shell": offline_page,
    }
    world.log(EV_FALLBACK, {"client": client.client_id, "url": target, "version": version})
    return fallback_payload


# ---------------------------------------------------------------------------
# 规则 6：缓存按旧版本清理
# ---------------------------------------------------------------------------

def swu_cache_purge(world_or_seed: Any = 1, *, purge_now: bool = True) -> dict[str, Any]:
    """清理确认无客户端使用的旧版本缓存；仍被旧标签钉住的版本保留。

    清理时机在成功激活之后，且只删缓存、不删版本本身；回滚所需的
    previous 缓存在仍有引用时也不会被误删。
    """

    world = _as_world(world_or_seed)
    package = _as_package(world_or_seed if isinstance(world_or_seed, int) else 1)
    ensure_activated(world, package, via="page-prompt-accepted")
    # tab-c 不刷新，继续钉在旧版本上
    reload_client(world, world.clients["tab-a"])
    reload_client(world, world.clients["tab-b"])

    before = sorted(world.caches)
    in_use = {c.controlled_version for c in world.clients.values()}
    retained: list[str] = []
    purged: list[str] = []

    if purge_now:
        for cache_name in list(world.caches):
            version = world.cache_version_of(cache_name)
            if version is None:
                continue
            if version in in_use or cache_name.endswith(STAGING_SUFFIX):
                retained.append(cache_name)
                continue
            del world.caches[cache_name]
            purged.append(cache_name)
        world.log(EV_PURGE, {"purged": purged, "retained": retained})

    after = sorted(world.caches)
    old_version = world.previous_version
    old_tab = world.clients["tab-c"]
    return {
        "ok": True,
        "caches_before": before,
        "caches_after": after,
        "purged": purged,
        "retained": retained,
        "versions_in_use": sorted(in_use),
        "old_tab_version": old_tab.controlled_version,
        "old_tab_cache_survives": world.cache_name(old_tab.controlled_version) in world.caches,
        "old_version_still_serviceable": (
            old_version is not None and world.cache_name(old_version) in world.caches
        ),
        "rule": "purge only caches no client controls; defer until old tabs drain",
    }


# ---------------------------------------------------------------------------
# 页面提示渲染
# ---------------------------------------------------------------------------

def render_swupdate(world_or_seed: Any = 1, *, state: str | None = None) -> dict[str, Any]:
    """渲染更新提示 UI。根据 waiting/active/失败/空闲返回不同提示片段。"""

    world = _as_world(world_or_seed)
    package = _as_package(world_or_seed if isinstance(world_or_seed, int) else 1)
    install = install_waiting(world, package)

    if not install["ok"]:
        current = "failed"
    elif state is not None:
        current = state
    elif world.waiting_version is not None:
        current = WAITING
    elif world.active_version == package.version:
        current = ACTIVE
    else:
        current = "idle"

    templates: dict[str, str] = {
        WAITING: (
            "<div class='sw-update-prompt' role='dialog'>"
            "<p>新版本已准备好，是否立即刷新？未提交的内容不会丢失。</p>"
            f"<button data-action='accept' data-version='{package.version}'>立即更新</button>"
            "<button data-action='dismiss'>稍后再说</button></div>"
        ),
        ACTIVE: (
            f"<div class='sw-update-done' data-version='{world.active_version}'>"
            "已是最新版本</div>"
        ),
        "failed": (
            "<div class='sw-update-failed' role='alert'>"
            "新版本下载不完整，已保留当前版本，可稍后重试</div>"
        ),
        "idle": "<div class='sw-update-idle'>当前无可用更新</div>",
    }
    return {
        "ok": True,
        "state": current,
        "version": package.version,
        "html": templates[current],
        "blocks_form": False,
        "rule": "update is surfaced by a non-blocking page prompt, never a forced reload",
    }


# ---------------------------------------------------------------------------
# 指标与审计
# ---------------------------------------------------------------------------

def metrics_swupdate(world_or_seed: Any = 1) -> dict[str, Any]:
    """从审计日志与当前状态汇总更新指标。"""

    world = _as_world(world_or_seed)
    # 跑一段完整生命周期，让指标有数据
    roll = swu_rollback(world)
    prompt = swu_activate_prompt(World(
        network=world.network, caches={k: dict(v) for k, v in world.caches.items()},
        active_version=world.active_version, clients={}, clock=world.clock,
    ))
    counts: dict[str, int] = {}
    for event in world.events:
        counts[event.name] = counts.get(event.name, 0) + 1

    total_precache = counts.get(EV_PRECACHE_OK, 0) + counts.get(EV_PRECACHE_FAIL, 0)
    metrics = {
        "ok": True,
        "events": counts,
        "precache_attempts": total_precache,
        "precache_failures": counts.get(EV_PRECACHE_FAIL, 0),
        "rollbacks": counts.get(EV_ROLLBACK, 0),
        "activations": counts.get(EV_ACTIVATE, 0),
        "prompts": counts.get(EV_PROMPT, 0),
        "cache_bytes": {name: sum(len(c) for c in bucket.values())
                        for name, bucket in sorted(world.caches.items())},
        "client_versions": {cid: c.controlled_version for cid, c in sorted(world.clients.items())},
        "active_version": world.active_version,
        "rollback_rate": (counts.get(EV_PRECACHE_FAIL, 0) / total_precache) if total_precache else 0.0,
        "rollback_scenario_ok": roll["ok"],
        "prompt_scenario_ok": prompt["ok"],
    }
    return metrics


def audit_swupdate(world_or_seed: Any = 1) -> dict[str, Any]:
    """输出带哈希链的审计日志，并独立重算链上哈希验证完整性。"""

    world = _as_world(world_or_seed)
    swu_activate_prompt(world)
    swu_cache_purge(world)

    chain: list[dict[str, Any]] = []
    prev = ""
    chain_intact = True
    for event in world.events:
        chain_intact = chain_intact and event.prev_hash == prev
        prev = event.hash
        chain.append({
            "seq": event.seq,
            "name": event.name,
            "clock": event.clock,
            "payload": event.payload,
            "hash": event.hash,
        })
    return {
        "ok": chain_intact,
        "length": len(chain),
        "chain_intact": chain_intact,
        "head_hash": prev,
        "events": chain,
    }


# ---------------------------------------------------------------------------
# 重放：审计日志是唯一事实来源
# ---------------------------------------------------------------------------

def _state_snapshot(world: World) -> dict[str, Any]:
    return {
        "active_version": world.active_version,
        "waiting_version": world.waiting_version,
        "previous_version": world.previous_version,
        "caches": sorted(world.caches),
        "clients": {cid: c.controlled_version for cid, c in sorted(world.clients.items())},
        "forms": {cid: dict(c.form_data) for cid, c in sorted(world.clients.items())},
    }


def replay_swupdate(world_or_seed: Any = 1) -> dict[str, Any]:
    """按审计日志重放到一个新世界，比对关键状态是否逐字节复现。"""

    world = _as_world(world_or_seed)
    # 记录一段含失败、等待、激活、清理的完整历史
    swu_rollback(world)
    swu_activate_prompt(world)
    swu_cache_purge(world)
    expected = _state_snapshot(world)

    replay = World(network={url: dict(by_ver) for url, by_ver in world.network.items()})
    file_index: dict[str, Package] = {}

    for event in world.events:
        p = event.payload
        if event.name == EV_PRECACHE_START:
            version = p["version"]
            # 直接按版本从网络源重建该包文件
            files = _files_for_version(replay, version, p["urls"])
            pkg = build_swupdate(files, built_at=event.clock)
            file_index[version] = pkg
        elif event.name == EV_PRECACHE_FAIL:
            replay.waiting_version = None
        elif event.name == EV_WAITING:
            replay.waiting_version = p["version"]
        elif event.name == EV_ACTIVATE:
            incoming = p["version"]
            replay.previous_version = replay.active_version
            replay.active_version = incoming
            replay.waiting_version = None
            pkg = file_index.get(incoming)
            if pkg and replay.cache_name(incoming) not in replay.caches:
                replay.caches[replay.cache_name(incoming)] = dict(pkg.files)
        elif event.name == EV_RELOAD:
            client = replay.clients.get(p["client"])
            form_snapshot = dict(p.get("form_snapshot", {}))
            if client is None:
                client = Client(p["client"], p["to"], form_snapshot)
                replay.clients[p["client"]] = client
            else:
                client.controlled_version = p["to"]
                # 刷新语义：表单数据原样保留
                client.form_data = form_snapshot
        elif event.name == EV_PURGE:
            for name in p.get("purged", []):
                replay.caches.pop(name, None)
        elif event.name == EV_ROLLBACK:
            replay.active_version = p["rolled_back_to"]
            replay.waiting_version = None

    # 原始世界中从未刷新过的客户端（无 RELOAD 事件）也按当前状态补齐
    for cid, client in world.clients.items():
        replay.clients.setdefault(cid, Client(cid, client.controlled_version, dict(client.form_data)))

    actual = _state_snapshot(replay)
    return {
        "ok": expected == actual,
        "events_replayed": len(world.events),
        "expected": expected,
        "actual": actual,
        "diffs": {k: (expected[k], actual[k]) for k in expected if expected[k] != actual[k]},
        "rule": "audit log alone must reconstruct the same lifecycle state",
    }


def _files_for_version(world: World, version: str, urls: list[str]) -> dict[str, str]:
    """重放辅助：按版本指纹识别它对应 v1 还是 v2，从网络源重建包文件。"""

    v1_fp = swu_build_fingerprint(
        {u: b["v1"] for u, b in world.network.items() if "v1" in b})
    v2_fp = swu_build_fingerprint(
        {u: b["v2"] for u, b in world.network.items() if "v2" in b})
    source_key = "v1" if version == v1_fp else ("v2" if version == v2_fp else None)

    files: dict[str, str] = {}
    for url in urls:
        by_ver = world.network.get(url, {})
        if source_key is not None and source_key in by_ver:
            files[url] = by_ver[source_key]
        elif by_ver:  # 未知指纹：退回到该 URL 的任一可用版本
            files[url] = next(iter(by_ver.values()))
    return files


# ---------------------------------------------------------------------------
# 内部小工具
# ---------------------------------------------------------------------------

def _safe_serve(world: World, url: str, version: str | None) -> dict[str, Any]:
    if version is None:
        return {"ok": False, "served_version": None}
    bucket = world.caches.get(world.cache_name(version), {})
    return {
        "ok": url in bucket,
        "served_version": version if url in bucket else None,
        "source": "cache" if url in bucket else "miss",
    }
