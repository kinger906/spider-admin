"""杏吧新版 SPA API 客户端（登录 / 线路 / 列表分页）。"""

from __future__ import annotations

import hashlib
import re
import time
from typing import Any
import requests

BUNDLE_INFO = "1, com.xingba.web.online"
DEFAULT_SITE = "https://www.bin7sha1n.website"
# zsxer 在 CI/部分网络 DNS 失败，已从默认线路移除
AUTH_LINES = (
    "https://auth-server.hhg3e.com",
    "https://auth-server.hah6w.com",
    "https://auth-server.xcfk3.com",
)
FALLBACK_CENTERS = (
    "https://center-server.hhg3e.com",
    "https://center-server.hah6w.com",
    "https://center-server.xcfk3.com",
)
FALLBACK_SEARCHES = (
    "https://search-server.hhg3e.com",
    "https://search-server.hah6w.com",
    "https://search-server.xcfk3.com",
)
FALLBACK_SOCIALS = (
    "https://social-server.hhg3e.com",
    "https://social-server.hah6w.com",
    "https://social-server.xcfk3.com",
)
FALLBACK_Z_S3 = "https://photos.x5ewt.com"
# 登录人机验证（PoW captcha）错误码；列表/下载用游客 token 即可
LOGIN_CAPTCHA_TYPE = 300007

JWT_RE = re.compile(r"eyJ[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+\.[a-zA-Z0-9_-]+")

# Search API: limit * page 不能过大（实测约 10000）
MAX_PAGE_PRODUCT = 10000


class PageOffsetTooLarge(RuntimeError):
    """Search/Social/Query 返回 limit * page is too large。"""


def max_safe_page(limit: int, product: int = MAX_PAGE_PRODUCT) -> int:
    lim = max(1, int(limit or 1))
    return max(1, product // lim)


def _bdecode(data: bytes, i: int = 0) -> tuple[Any, int]:
    """最小 bencode 解码（只够算 infohash / magnet）。"""
    if i >= len(data):
        raise ValueError("truncated bencode")
    c = data[i : i + 1]
    if c == b"i":
        j = data.index(b"e", i)
        return int(data[i + 1 : j]), j + 1
    if c == b"l":
        out: list[Any] = []
        i += 1
        while data[i : i + 1] != b"e":
            v, i = _bdecode(data, i)
            out.append(v)
        return out, i + 1
    if c == b"d":
        out_d: dict[bytes, Any] = {}
        i += 1
        while data[i : i + 1] != b"e":
            k, i = _bdecode(data, i)
            v, i = _bdecode(data, i)
            out_d[k] = v
        return out_d, i + 1
    colon = data.index(b":", i)
    n = int(data[i:colon])
    start = colon + 1
    end = start + n
    return data[start:end], end


def _as_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(x).rstrip("/") for x in value if x]
    return [str(value).rstrip("/")]


def _prefer_hosts(hosts: list[str], *fallbacks: str) -> list[str]:
    """优先 API 返回线路；过滤 zsxer（DNS 常失败）。"""
    ordered: list[str] = []
    seen: set[str] = set()

    def add(h: str) -> None:
        h = (h or "").rstrip("/")
        if not h or h in seen or "zsxer" in h:
            return
        seen.add(h)
        ordered.append(h)

    for h in list(hosts) + list(fallbacks):
        add(h)
    return ordered


class XingbaSpaClient:
    def __init__(
        self,
        site_base: str = DEFAULT_SITE,
        user_name: str = "",
        password: str = "",
        timeout: float = 30,
    ):
        self.site_base = site_base.rstrip("/")
        self.user_name = user_name
        self.password = password
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": (
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/155.0.0.0 Safari/537.36"
                ),
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Origin": self.site_base,
                "Referer": f"{self.site_base}/",
                "x-bundle-info": BUNDLE_INFO,
            }
        )
        self.centers: list[str] = list(FALLBACK_CENTERS)
        self.searches: list[str] = list(FALLBACK_SEARCHES)
        self.socials: list[str] = list(FALLBACK_SOCIALS)
        self.z_s3: str = FALLBACK_Z_S3
        self.token: str = ""

    def bootstrap(self) -> None:
        self.refresh_lines()
        # 账号登录常触发人机验证(300007)；游客 token 已足够 Search/Download
        if self.user_name and self.password:
            try:
                self.login(self.user_name, self.password)
                return
            except Exception:
                pass
        self.guest_login()

    def refresh_lines(self) -> None:
        last_err: Exception | None = None
        # DNS/连接失败要快失败，好切下一条线路
        probe_timeout = min(12.0, float(self.timeout))
        for auth in AUTH_LINES:
            try:
                resp = self.session.get(
                    f"{auth}/Auth/Guest/Token",
                    params={"package_id": 1},
                    timeout=probe_timeout,
                )
                resp.raise_for_status()
                data = resp.json()
                if not isinstance(data, dict):
                    continue
                self.centers = _prefer_hosts(
                    _as_list(data.get("center-server")), *FALLBACK_CENTERS
                )
                self.searches = _prefer_hosts(
                    _as_list(data.get("search-server")), *FALLBACK_SEARCHES
                )
                self.socials = _prefer_hosts(
                    _as_list(data.get("social-server")), *FALLBACK_SOCIALS
                )
                z_hosts = _prefer_hosts(_as_list(data.get("z-s3")), FALLBACK_Z_S3)
                if z_hosts:
                    self.z_s3 = z_hosts[0]
                if self.centers and self.searches:
                    return
            except Exception as e:
                last_err = e
        # auth 全挂 / 404：用内置非 zsxer 兜底
        self.centers = list(FALLBACK_CENTERS)
        self.searches = list(FALLBACK_SEARCHES)
        self.socials = list(FALLBACK_SOCIALS)
        if last_err:
            pass

    def guest_login(self) -> str:
        """游客登录：Header Token，可拉取版块列表与种子。"""
        last_err: Exception | None = None
        probe_timeout = min(12.0, float(self.timeout))
        body = {"package_id": 1}
        for center in self.centers:
            try:
                resp = self.session.post(
                    f"{center}/User/Account/Guest",
                    json=body,
                    timeout=probe_timeout,
                )
                token = resp.headers.get("Token") or resp.headers.get("token") or ""
                data: Any = None
                if resp.ok:
                    try:
                        data = resp.json()
                    except Exception:
                        data = None
                if (
                    resp.status_code == 200
                    and token
                    and (
                        not isinstance(data, dict)
                        or str(data.get("status", "")).upper() == "SUCCESS"
                    )
                ):
                    self.token = token
                    self.session.headers["authorization"] = token
                    self.centers = [center] + [c for c in self.centers if c != center]
                    return token
                last_err = RuntimeError(
                    f"{center} guest -> {resp.status_code} {resp.text[:200]}"
                )
            except Exception as e:
                last_err = e
                continue
        # 最后试 SSR 嵌入 token（旧站）
        token = self._guest_token_from_ssr()
        if token:
            self.token = token
            self.session.headers["authorization"] = token
            return token
        raise RuntimeError(f"SPA guest login failed: {last_err}")

    def login(self, user_name: str, password: str) -> str:
        body = {
            "user_name": user_name,
            "pass_word": password,
            "package_id": 1,
        }
        last_err: Exception | None = None
        probe_timeout = min(12.0, float(self.timeout))
        for center in self.centers:
            try:
                resp = self.session.post(
                    f"{center}/User/Account/Login",
                    json=body,
                    timeout=probe_timeout,
                )
                data: Any = None
                try:
                    data = resp.json() if resp.content else None
                except Exception:
                    data = None
                # 人机验证挑战体里也有 eyJ...，绝不能当登录 token
                if isinstance(data, dict):
                    status = str(data.get("status", "")).upper()
                    msg = data.get("msg")
                    if status != "SUCCESS":
                        mtype = msg.get("type") if isinstance(msg, dict) else None
                        if mtype == LOGIN_CAPTCHA_TYPE:
                            raise RuntimeError(
                                f"{center} login requires captcha (type={LOGIN_CAPTCHA_TYPE})"
                            )
                        last_err = RuntimeError(
                            f"{center} login -> {resp.status_code} {resp.text[:200]}"
                        )
                        continue
                token = resp.headers.get("Token") or resp.headers.get("token") or ""
                if not token and isinstance(data, dict):
                    # 仅 SUCCESS 响应才从 body 取 token
                    if str(data.get("status", "")).upper() == "SUCCESS":
                        token = self._find_jwt(data) or ""
                if resp.status_code == 200 and token:
                    self.token = token
                    self.session.headers["authorization"] = token
                    self.centers = [center] + [c for c in self.centers if c != center]
                    return token
                last_err = RuntimeError(
                    f"{center} login -> {resp.status_code} {resp.text[:200]}"
                )
            except RuntimeError as e:
                # captcha：换中心也一样，直接抛出让 bootstrap 走 guest
                if "captcha" in str(e):
                    raise
                last_err = e
                continue
            except Exception as e:
                last_err = e
                continue
        raise RuntimeError(f"SPA login failed: {last_err}")

    def query_posts(
        self,
        *,
        category_id: str,
        page: int,
        limit: int = 16,
        range_days: int | None = 180,
        sort_field: str = "create_time",
        create_time_lt: int | None = None,
    ) -> dict[str, Any]:
        """按新主题排序拉取一页帖子。返回 {count, list}。

        create_time_lt：时间窗上界（不含），用于突破 limit*page 深度限制。
        """
        page_i = int(page)
        limit_i = int(limit)
        if page_i * limit_i > MAX_PAGE_PRODUCT:
            raise PageOffsetTooLarge(
                f"limit*page too large locally: {limit_i}*{page_i}>{MAX_PAGE_PRODUCT}"
            )
        # 注意：版块真实帖大量也是 type=4（数字 id）；广告是 id 前缀 po.*，勿在此按 type 排除
        and_filters: list[dict[str, Any]] = [
            {"field": "categories_id", "op": "$eq", "value": str(category_id)},
            {"field": "status", "op": "$in", "value": [1, 8]},
        ]
        if range_days is not None and int(range_days) > 0:
            gte = int(time.time()) - int(range_days) * 24 * 3600
            and_filters.append(
                {"field": "create_time", "op": "$gte", "value": gte}
            )
        if create_time_lt is not None:
            and_filters.append(
                {"field": "create_time", "op": "$lt", "value": int(create_time_lt)}
            )
        payload = [
            {
                "name": "social.post",
                "limit": limit_i,
                "page": page_i,
                "and": and_filters,
                "sort": [{"field": sort_field, "order": "DESC"}],
            }
        ]
        last_err: Exception | None = None
        for search in self.searches:
            try:
                resp = self.session.post(
                    f"{search}/Search/Social/Query",
                    json=payload,
                    timeout=self.timeout,
                )
                if resp.status_code == 406 and not self.token:
                    # retry after SSR guest token
                    self.token = self._guest_token_from_ssr()
                    if self.token:
                        self.session.headers["authorization"] = self.token
                        resp = self.session.post(
                            f"{search}/Search/Social/Query",
                            json=payload,
                            timeout=self.timeout,
                        )
                resp.raise_for_status()
                data = resp.json()
                if str(data.get("status", "")).upper() != "SUCCESS":
                    msg = str(data.get("msg") or data)
                    if "limit * page is too large" in msg or "too large" in msg:
                        raise PageOffsetTooLarge(f"query failed: {data}")
                    raise RuntimeError(f"query failed: {data}")
                block = (data.get("msg") or [None])[0] or {}
                self.searches = [search] + [x for x in self.searches if x != search]
                return {
                    "count": int(block.get("count") or 0),
                    "list": list(block.get("list") or []),
                }
            except PageOffsetTooLarge:
                raise
            except Exception as e:
                last_err = e
        raise RuntimeError(f"Search/Social/Query failed: {last_err}")

    def _new_session(self) -> requests.Session:
        """线程内独立 Session（共享同一套鉴权头）。"""
        s = requests.Session()
        s.headers.update(dict(self.session.headers))
        return s

    def trend_read(
        self,
        for_id: str,
        *,
        post_type: int = 1,
        session: requests.Session | None = None,
    ) -> dict[str, Any]:
        """详情：含 attachments[].resource.name（真实 CDN 文件名）。"""
        sess = session or self.session
        body = {"for_id": str(for_id), "type": int(post_type)}
        last_err: Exception | None = None
        for social in self.socials:
            try:
                resp = sess.post(
                    f"{social}/Social/Trend/Read",
                    json=body,
                    timeout=self.timeout,
                )
                resp.raise_for_status()
                data = resp.json()
                if str(data.get("status", "")).upper() != "SUCCESS":
                    raise RuntimeError(f"trend_read failed: {data}")
                self.socials = [social] + [x for x in self.socials if x != social]
                msg = data.get("msg")
                return msg if isinstance(msg, dict) else {}
            except Exception as e:
                last_err = e
        raise RuntimeError(f"Social/Trend/Read failed: {last_err}")

    def trend_download(
        self,
        *,
        for_id: str,
        file_hash: str,
        post_type: int = 1,
        download_type: int = 1,
    ) -> dict[str, Any]:
        """登记下载（站点点击附件时会先调这个），不返回种子内容。"""
        body = {
            "type": int(post_type),
            "download_type": int(download_type),
            "for_id": str(for_id),
            "hash": str(file_hash),
        }
        last_err: Exception | None = None
        for social in self.socials:
            try:
                resp = self.session.post(
                    f"{social}/Social/Trend/Download",
                    json=body,
                    timeout=self.timeout,
                )
                resp.raise_for_status()
                data = resp.json()
                if str(data.get("status", "")).upper() != "SUCCESS":
                    raise RuntimeError(f"trend_download failed: {data}")
                self.socials = [social] + [x for x in self.socials if x != social]
                return data if isinstance(data, dict) else {}
            except Exception as e:
                last_err = e
        raise RuntimeError(f"Social/Trend/Download failed: {last_err}")

    def torrent_cdn_url(self, resource_name: str) -> str:
        """resource.name → CDN 上的 .torrent 直链（迅雷常拉不动该域名）。

        storage_type=1 广告/推荐贴会给占位名 master.torrent，不是真实种子。
        """
        name = (resource_name or "").lstrip("/")
        if not name or name == "master.torrent":
            return ""
        return f"{self.z_s3.rstrip('/')}/{name}"

    def fetch_torrent_bytes(
        self,
        torrent_url: str,
        *,
        session: requests.Session | None = None,
    ) -> bytes:
        sess = session or self.session
        resp = sess.get(torrent_url, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.content
        if not data.startswith(b"d") or b"4:info" not in data:
            raise RuntimeError(f"not a torrent: {torrent_url} len={len(data)}")
        return data

    @staticmethod
    def torrent_to_magnet(raw: bytes) -> str:
        """从 .torrent 字节算出 magnet（迅雷可直接添加）。"""
        meta, _ = _bdecode(raw, 0)
        if not isinstance(meta, dict):
            raise RuntimeError("invalid torrent root")
        info = meta.get(b"info")
        if not isinstance(info, dict):
            raise RuntimeError("torrent missing info")
        idx = raw.index(b"4:info") + 6
        _, end = _bdecode(raw, idx)
        infohash = hashlib.sha1(raw[idx:end]).hexdigest().upper()
        # 迅雷只需 infohash；不拼 announce-list（往往几十个 &tr=，又长又无用）
        return f"magnet:?xt=urn:btih:{infohash}"

    def resolve_attachment_urls(
        self,
        for_id: str,
        *,
        register_download: bool = False,
        session: requests.Session | None = None,
    ) -> list[dict[str, Any]]:
        """详情附件 → torrent_url + magnet（优先用 magnet 给下载器）。

        Trend/Read 现在常不带 resource.name；需再调 Trend/Download 取 CDN 文件名。
        register_download 保留兼容：为 True 时即使已有 name 也会再登记一次。
        """
        sess = session or self.session
        detail = self.trend_read(for_id, session=sess)
        out: list[dict[str, Any]] = []
        for att in detail.get("attachments") or []:
            if not isinstance(att, dict):
                continue
            file_obj = att.get("file") if isinstance(att.get("file"), dict) else {}
            resource = att.get("resource") if isinstance(att.get("resource"), dict) else {}
            resource_name = str(resource.get("name") or "")
            file_hash = str(file_obj.get("hash") or "")
            # Read 无 name / 仅占位 master.torrent 时，用 Download 换真实 CDN 名
            need_dl = bool(file_hash) and (
                register_download
                or not resource_name
                or resource_name == "master.torrent"
            )
            if need_dl:
                try:
                    dl = self.trend_download(for_id=for_id, file_hash=file_hash)
                    msg = dl.get("msg") if isinstance(dl, dict) else {}
                    if isinstance(msg, dict):
                        res = (
                            msg.get("resource")
                            if isinstance(msg.get("resource"), dict)
                            else {}
                        )
                        name = str(res.get("name") or "")
                        if name:
                            resource_name = name
                except Exception:
                    pass
            torrent_url = self.torrent_cdn_url(resource_name)
            magnet = ""
            if torrent_url:
                try:
                    raw = self.fetch_torrent_bytes(torrent_url, session=sess)
                    magnet = self.torrent_to_magnet(raw)
                except Exception:
                    magnet = ""
            out.append(
                {
                    "name": file_obj.get("name") or resource_name or "",
                    "size": file_obj.get("size"),
                    "mime": file_obj.get("mime") or "",
                    "hash": file_hash,
                    "resource_name": resource_name,
                    "torrent_url": torrent_url,
                    "magnet": magnet,
                }
            )
        return out

    def resolve_attachments_many(
        self,
        post_ids: list[str],
        *,
        workers: int = 8,
    ) -> dict[str, list[dict[str, Any]] | Exception]:
        """并行解析多帖附件；返回 post_id → attachments 或 Exception。"""
        from concurrent.futures import ThreadPoolExecutor, as_completed

        ids = [str(p).strip() for p in post_ids if str(p).strip()]
        if not ids:
            return {}
        workers = max(1, min(int(workers or 1), 16, len(ids)))

        def _one(pid: str) -> tuple[str, list[dict[str, Any]] | Exception]:
            sess = self._new_session()
            try:
                return pid, self.resolve_attachment_urls(pid, session=sess)
            except Exception as e:
                return pid, e
            finally:
                sess.close()

        out: dict[str, list[dict[str, Any]] | Exception] = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = [pool.submit(_one, pid) for pid in ids]
            for fut in as_completed(futs):
                pid, res = fut.result()
                out[pid] = res
        return out

    def _guest_token_from_ssr(self) -> str:
        url = (
            f"{self.site_base}/mainPage/"
            "666a736faa91b688401ae8da/132/798?filter=publish&range=all"
        )
        try:
            resp = self.session.get(
                url,
                headers={"Accept": "text/html"},
                timeout=self.timeout,
            )
            resp.raise_for_status()
            m = JWT_RE.search(resp.text)
            return m.group(0) if m else ""
        except Exception:
            return ""

    @staticmethod
    def _find_jwt(obj: Any) -> str | None:
        if isinstance(obj, dict):
            for k, v in obj.items():
                if k == "token" and isinstance(v, str) and v.startswith("eyJ"):
                    return v
                found = XingbaSpaClient._find_jwt(v)
                if found:
                    return found
        elif isinstance(obj, list):
            for item in obj:
                found = XingbaSpaClient._find_jwt(item)
                if found:
                    return found
        elif isinstance(obj, str) and obj.startswith("eyJ"):
            m = JWT_RE.search(obj)
            return m.group(0) if m else None
        return None
