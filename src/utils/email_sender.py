"""
统一邮件发送模块 — 支持多 SMTP 提供商自动切换 + 本地报告备份

支持的提供商（按优先级）：
1. 163 邮箱  (smtp.163.com:465 SSL)
2. Gmail     (smtp.gmail.com:465 SSL / 587 STARTTLS)
3. Outlook   (smtp-mail.outlook.com:587 STARTTLS)
4. QQ 邮箱   (smtp.qq.com:465 SSL)

配置方式（.env）：
    NOTIFICATION_EMAIL=your@163.com              # 发件人邮箱
    NOTIFICATION_EMAIL_PASSWORD=your_auth_code    # 授权码（非登录密码）
    SMTP_PROVIDER=auto                            # auto | 163 | gmail | outlook | qq

当 SMTP_PROVIDER=auto 时，自动根据邮箱后缀检测提供商。
若所有 SMTP 方式均失败，报告仍会保存在 reports/ 目录。
"""

import os
import logging
import mimetypes
import re
import smtplib
import socket
import ssl
import time
from datetime import datetime
from email.header import Header
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email.mime.image import MIMEImage
from email import encoders
from email.utils import formataddr
from pathlib import Path
from typing import Optional, List, Tuple

import requests
from dotenv import load_dotenv
from src.utils.report_retention import EMAIL_REPORT_PATTERNS, purge_named_artifacts
from src.utils.store_profile import get_store_profile

logger = logging.getLogger(__name__)
IMG_SRC_PATTERN = re.compile(r'(<img\b[^>]*?\bsrc=["\'])(https?://[^"\']+)(["\'][^>]*>)', re.IGNORECASE)
_BRACKET_PREFIX = re.compile(r"^\[([^\]]+)\]\s*")
_KNOWN_STORE_TAGS = ("aquaverve", "grovepop", "aquarides", "dajian", "三店汇总")
_BODY_OPEN_TAG_RE = re.compile(r"(<body\b[^>]*>)", re.IGNORECASE)
PROJECT_ROOT = Path(__file__).resolve().parents[2]
_ENV_LOADED = False
EMAIL_REPORT_RETENTION_DAYS = int(os.getenv("EMAIL_REPORT_RETENTION_DAYS", "3") or 3)

# Inline images are table thumbnails. GIGA source images are 2-6 MB originals,
# and 24 of them pushed reprice emails to ~90 MB, past 163's size limit, so the
# server reset the connection mid-DATA ("Server not connected").
INLINE_IMAGE_MAX_PX = 240
INLINE_IMAGE_MAX_BYTES = 200 * 1024
INLINE_IMAGES_TOTAL_MAX_BYTES = 3 * 1024 * 1024

_STORE_DISPLAY_META = {
    "aquaverve": (
        "AquaVerve 主店(家居)",
        "#1a365d",
        "🏪 所属店铺：主店 AquaVerve（家居 / Dajian）",
    ),
    "grovepop": (
        "GrovePop 庭院宠物",
        "#1e6b3a",
        "🌿 所属店铺：分店 GrovePop（户外庭院 / 宠物）",
    ),
    "aquarides": (
        "AquaRides 汽配",
        "#8b2635",
        "🚗 所属店铺：汽配店 AquaRides（Auto Parts）",
    ),
}


def _store_brand_meta() -> Tuple[str, str, str, str]:
    """Return (brand, from_display, badge_bg, badge_label) for the active store."""
    brand = str(getattr(get_store_profile(), "brand_name", "") or "").strip() or "Store"
    meta = _STORE_DISPLAY_META.get(brand.lower())
    if meta:
        return (brand, *meta)
    return (brand, brand, "#334155", f"🏬 所属店铺：{brand}")


def brand_email_subject(subject: str) -> str:
    """Prefix subject with [brand_name] for multi-store inbox filtering.

    Only skip prefixing when the leading ``[...]`` actually names a store
    (current brand or a known store tag); task-type prefixes like
    ``[Semantic Rewrite]`` or ``[广告恢复审计]`` still receive the store tag.
    """
    text = str(subject or "").strip()
    if not text:
        text = "(no subject)"
    brand = _store_brand_meta()[0]
    m = _BRACKET_PREFIX.match(text)
    if m:
        leading_tag = m.group(1).strip().lower()
        known = {brand.lower(), *_KNOWN_STORE_TAGS}
        if any(tag in leading_tag for tag in known):
            return text
    return f"[{brand}] {text}"


def _inject_store_banner(html_body: str, subject: str = "") -> str:
    """Prepend a high-contrast store identity banner to single-store HTML emails."""
    if not html_body or "data-store-banner=" in html_body:
        return html_body
    if "三店汇总" in subject or "三店运营日报" in subject:
        return html_body
    _, _, badge_bg, badge_label = _store_brand_meta()
    banner = (
        f'<div data-store-banner="1" style="background:{badge_bg};color:#fff;'
        f'padding:8px 14px;border-radius:6px;font-size:14px;font-weight:700;'
        f'margin:0 0 12px 0;font-family:Arial,sans-serif;">{badge_label}</div>'
    )
    if _BODY_OPEN_TAG_RE.search(html_body):
        return _BODY_OPEN_TAG_RE.sub(rf"\1\n{banner}", html_body, count=1)
    return f"{banner}\n{html_body}"
# ---------------------------------------------------------------------------
# SMTP 提供商配置: (显示名, 主机, 端口, 是否SSL, 是否STARTTLS)
# ---------------------------------------------------------------------------
SMTP_PROVIDERS = {
    "163": [
        ("163-SSL", "smtp.163.com", 465, True, False),
    ],
    "gmail": [
        ("Gmail-SSL", "smtp.gmail.com", 465, True, False),
        ("Gmail-STARTTLS", "smtp.gmail.com", 587, False, True),
    ],
    "outlook": [
        ("Outlook-STARTTLS", "smtp-mail.outlook.com", 587, False, True),
    ],
    "hotmail": [
        ("Hotmail-STARTTLS", "smtp-mail.outlook.com", 587, False, True),
    ],
    "qq": [
        ("QQ-SSL", "smtp.qq.com", 465, True, False),
    ],
}


# ---------------------------------------------------------------------------
# 提供商检测 & 连接方式排序
# ---------------------------------------------------------------------------
def detect_provider(email: str) -> str:
    """根据邮箱后缀检测 SMTP 提供商"""
    email = email.lower()
    if "@163." in email:
        return "163"
    elif "@gmail." in email:
        return "gmail"
    elif "@outlook." in email or "@hotmail." in email or "@live." in email:
        return "outlook"
    elif "@qq." in email:
        return "qq"
    return "163"  # 默认用 163


def _smtp_local_hostname() -> str:
    """Return an EHLO/HELO name 163 and other picky SMTPs will accept.

    Windows DHCP/NetBIOS names can become ``LioninBamboo.DHCP HOST`` (space
    included). 163 replies ``500 Error: bad syntax`` to that EHLO and then
    every scheduled email silently fails.
    """
    raw = (socket.getfqdn() or socket.gethostname() or "").strip()
    if (
        not raw
        or " " in raw
        or any(ord(ch) > 127 for ch in raw)
        or raw.startswith(".")
        or raw.endswith(".")
    ):
        return "localhost"
    return raw


def get_smtp_attempts(email: str) -> List[Tuple[str, str, int, bool, bool]]:
    """
    获取所有要尝试的 SMTP 连接方式（按优先级排列）。
    优先匹配邮箱的提供商，再追加其他方式作为后备。
    """
    forced = os.getenv("SMTP_PROVIDER", "auto").lower()
    if forced != "auto" and forced in SMTP_PROVIDERS:
        return list(SMTP_PROVIDERS[forced])

    primary = detect_provider(email)
    attempts = list(SMTP_PROVIDERS.get(primary, []))

    # Other providers only make sense when the sender account lives there too;
    # a 163 password never authenticates at Gmail/QQ/Outlook. Opt-in only.
    if os.getenv("SMTP_TRY_OTHER_PROVIDERS", "0").strip().lower() not in {"1", "true", "yes"}:
        return attempts

    # 追加其他提供商（去重）
    seen_hosts = {(a[1], a[2]) for a in attempts}
    for provider_key, configs in SMTP_PROVIDERS.items():
        if provider_key == primary:
            continue
        for cfg in configs:
            if (cfg[1], cfg[2]) not in seen_hosts:
                attempts.append(cfg)
                seen_hosts.add((cfg[1], cfg[2]))

    return attempts


def _smtp_retry_backoff() -> List[int]:
    """Seconds to wait before each retry round (env SMTP_RETRY_BACKOFF, e.g. "20,60,180")."""
    raw = os.getenv("SMTP_RETRY_BACKOFF", "20,60,180")
    waits: List[int] = []
    for part in raw.split(","):
        part = part.strip()
        if part.isdigit():
            waits.append(int(part))
    return waits


# ---------------------------------------------------------------------------
# 主发送函数
# ---------------------------------------------------------------------------
def send_email(
    subject: str,
    html_body: str,
    to_email: Optional[str] = None,
    attachments: Optional[List[str]] = None,
    retry_delay: float = 2.0,
    send_smtp: bool = True,
) -> bool:
    """
    发送 HTML 邮件（自动多提供商重试）。

    无论 SMTP 是否成功，都会先保存一份本地 HTML 报告到 reports/。

    Args:
        subject:      邮件主题
        html_body:    HTML 格式正文
        to_email:     收件人（默认发给自己）
        attachments:  附件文件路径列表
        retry_delay:  两次尝试之间的间隔秒数

    Returns:
        是否发送成功（True=邮件已送达, False=所有方式均失败但报告已保存本地）
    """
    _ensure_env_loaded()
    subject = brand_email_subject(subject)
    html_body = _inject_store_banner(html_body, subject=subject)

    # ---- 本地保存（保底） ----
    local_path = _save_local_report(subject, html_body)

    if not send_smtp:
        logger.info(f"local-only email report (SMTP skipped): {local_path}")
        return True

    # ---- 检查凭据 ----
    sender = os.getenv("NOTIFICATION_EMAIL", "").strip().strip("'\"")
    password = os.getenv("NOTIFICATION_EMAIL_PASSWORD", "").strip().strip("'\"")

    if not sender or not password:
        logger.warning("邮件凭据未配置 (NOTIFICATION_EMAIL / NOTIFICATION_EMAIL_PASSWORD)")
        logger.info(f"📄 报告已保存到本地: {local_path}")
        _send_toast_notification(subject, local_path)
        return False

    if not to_email:
        to_email = sender

    # ---- 构建 MIME 邮件 ----
    msg = _build_mime_message(sender, to_email, subject, html_body, attachments)

    # ---- 依次尝试所有 SMTP 方式 ----
    attempts = get_smtp_attempts(sender)

    # 163 intermittently drops the connection at EHLO or DNS blips out; one
    # try lost ~6% of reports. Retry the whole attempt list with backoff,
    # except on auth failures (retrying a bad password can lock the account).
    backoff = _smtp_retry_backoff() if retry_delay > 0 else [0] * len(_smtp_retry_backoff())
    for round_no in range(len(backoff) + 1):
        if round_no:
            wait = backoff[round_no - 1]
            logger.info(f"SMTP 第 {round_no} 次重试，{wait}s 后再试: {subject[:50]}")
            time.sleep(wait)
        auth_failed = False
        for method_name, host, port, use_ssl, use_starttls in attempts:
            try:
                _send_via_smtp(host, port, use_ssl, use_starttls,
                               sender, password, to_email, msg)
                logger.info(f"📧 邮件已发送: {subject[:50]}... (via {method_name})")
                return True
            except smtplib.SMTPAuthenticationError as e:
                logger.warning(f"SMTP {method_name} ({host}:{port}) 认证失败: {e}")
                auth_failed = True
            except Exception as e:
                logger.warning(f"SMTP {method_name} ({host}:{port}) 失败: {e}")
            time.sleep(retry_delay)
        if auth_failed:
            break

    # 全部失败
    logger.error(f"邮件发送失败（所有方式均失败）: {subject[:50]}")
    logger.info(f"📄 报告已保存到本地: {local_path}")
    _send_toast_notification(subject, local_path)
    return False


def _ensure_env_loaded() -> None:
    global _ENV_LOADED
    if _ENV_LOADED:
        return
    load_dotenv(PROJECT_ROOT / '.env', override=False)
    _ENV_LOADED = True


def _prefer_thumbnail_variant(url: str) -> str:
    """Downsize signed source images before embedding them into email."""
    return (
        str(url or '')
        .replace('w_800%2Ch_800', 'w_120%2Ch_120')
        .replace('w_800,h_800', 'w_120,h_120')
    )


def _shrink_inline_image(content: bytes, subtype: str):
    """Return (bytes, subtype) small enough to inline, or None to keep the remote URL.

    Images already under INLINE_IMAGE_MAX_BYTES pass through unchanged. Larger
    ones are downscaled to INLINE_IMAGE_MAX_PX and re-encoded as JPEG.
    """
    if len(content) <= INLINE_IMAGE_MAX_BYTES:
        return content, subtype
    try:
        from io import BytesIO
        from PIL import Image

        with Image.open(BytesIO(content)) as img:
            img.thumbnail((INLINE_IMAGE_MAX_PX, INLINE_IMAGE_MAX_PX))
            if img.mode not in ('RGB', 'L'):
                img = img.convert('RGB')
            out = BytesIO()
            img.save(out, format='JPEG', quality=80, optimize=True)
        data = out.getvalue()
    except Exception as e:
        logger.warning(f"内嵌邮件图片缩图失败, 保留远程链接 ({e})")
        return None
    if len(data) > INLINE_IMAGE_MAX_BYTES:
        return None
    return data, 'jpeg'


def _inline_remote_images(html_body: str, max_images: int = 24):
    """Convert remote <img> URLs into CID inline attachments for better email rendering.

    Each image is shrunk to a thumbnail and the total inlined bytes are capped,
    so the message stays well under the SMTP size limit. Images that cannot be
    shrunk, or that would exceed the budget, keep their remote URL.
    """
    if not html_body:
        return html_body, []

    replacements = {}
    inline_parts = []
    inlined_bytes = 0

    for match in IMG_SRC_PATTERN.finditer(html_body):
        original_url = match.group(2)
        if original_url in replacements:
            continue
        if len(replacements) >= max_images:
            break

        fetch_url = _prefer_thumbnail_variant(original_url)
        try:
            resp = requests.get(fetch_url, timeout=20, verify=False)
            if resp.status_code != 200 or not resp.content:
                continue

            content_type = (resp.headers.get('Content-Type') or '').split(';')[0].strip().lower()
            if not content_type.startswith('image/'):
                guessed, _ = mimetypes.guess_type(fetch_url)
                content_type = guessed or 'image/jpeg'
            subtype = content_type.split('/')[-1] or 'jpeg'
            if subtype == 'jpg':
                subtype = 'jpeg'

            shrunk = _shrink_inline_image(resp.content, subtype)
            if shrunk is None:
                continue
            content, subtype = shrunk
            if inlined_bytes + len(content) > INLINE_IMAGES_TOTAL_MAX_BYTES:
                break
            inlined_bytes += len(content)

            cid = f'inline-image-{len(inline_parts) + 1}'
            image_part = MIMEImage(content, _subtype=subtype)
            image_part.add_header('Content-ID', f'<{cid}>')
            image_part.add_header('Content-Disposition', 'inline', filename=f'{cid}.{subtype}')
            inline_parts.append(image_part)
            replacements[original_url] = f'cid:{cid}'
        except Exception as e:
            logger.warning(f"内嵌邮件图片失败: {fetch_url[:120]} ({e})")

    if replacements:
        def _replace(match_obj):
            src = match_obj.group(2)
            return f"{match_obj.group(1)}{replacements.get(src, src)}{match_obj.group(3)}"

        html_body = IMG_SRC_PATTERN.sub(_replace, html_body)

    return html_body, inline_parts


# ---------------------------------------------------------------------------
# 内部实现
# ---------------------------------------------------------------------------
def _build_mime_message(
    sender: str,
    to_email: str,
    subject: str,
    html_body: str,
    attachments: Optional[List[str]],
) -> MIMEMultipart:
    """构建 MIME 邮件对象"""
    msg = MIMEMultipart("mixed")
    msg["Subject"] = subject
    if sender and "<" not in sender:
        _, from_display, _, _ = _store_brand_meta()
        msg["From"] = formataddr((str(Header(from_display, "utf-8")), sender))
    else:
        msg["From"] = sender
    msg["To"] = to_email

    # HTML 正文 + 内嵌图片
    html_body, inline_parts = _inline_remote_images(html_body)
    related_part = MIMEMultipart("related")
    html_part = MIMEMultipart("alternative")
    html_part.attach(MIMEText(html_body, "html", "utf-8"))
    related_part.attach(html_part)
    for image_part in inline_parts:
        related_part.attach(image_part)
    msg.attach(related_part)

    # 附件
    if attachments:
        for filepath in attachments:
            if not os.path.exists(filepath):
                continue
            try:
                with open(filepath, "rb") as f:
                    part = MIMEBase("application", "octet-stream")
                    part.set_payload(f.read())
                    encoders.encode_base64(part)
                    part.add_header(
                        "Content-Disposition",
                        f'attachment; filename="{os.path.basename(filepath)}"',
                    )
                    msg.attach(part)
            except Exception as e:
                logger.warning(f"附件 {filepath} 添加失败: {e}")

    return msg


def _send_via_smtp(
    host: str,
    port: int,
    use_ssl: bool,
    use_starttls: bool,
    sender: str,
    password: str,
    to_email: str,
    msg: MIMEMultipart,
) -> None:
    """
    通过指定的 SMTP 服务器发送邮件。
    成功则静默返回；失败则抛出异常供调用方处理。
    """
    ctx = ssl.create_default_context()
    local_hostname = _smtp_local_hostname()

    if use_ssl:
        server = smtplib.SMTP_SSL(
            host, port, timeout=30, context=ctx, local_hostname=local_hostname
        )
    else:
        server = smtplib.SMTP(host, port, timeout=30, local_hostname=local_hostname)
        if use_starttls:
            server.ehlo(local_hostname)
            server.starttls(context=ctx)

    try:
        ehlo_code, _resp = server.ehlo(local_hostname)
        if ehlo_code >= 400:
            server.helo(local_hostname)
        # 163 advertises PLAIN but rejects the initial AUTH PLAIN blob, and
        # after a failed EHLO it advertises nothing. Force LOGIN either way.
        if host.endswith("163.com") or not server.esmtp_features.get("auth"):
            server.esmtp_features["auth"] = "LOGIN"
        server.login(sender, password)
        server.send_message(msg)
    finally:
        try:
            server.quit()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 本地报告 & 桌面通知
# ---------------------------------------------------------------------------
def _save_local_report(subject: str, html_body: str) -> str:
    """保存报告为本地 HTML 文件，返回文件路径"""
    reports_dir = PROJECT_ROOT / "reports"
    reports_dir.mkdir(parents=True, exist_ok=True)

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    filepath = reports_dir / f"daily_report_{ts}.html"

    with open(filepath, "w", encoding="utf-8") as f:
        f.write(html_body)

    _purge_old_email_report_artifacts(reports_dir)
    logger.info(f"📄 本地报告已保存: {filepath}")
    return str(filepath)


def _purge_old_email_report_artifacts(
    reports_dir: Path,
    keep_days: int = EMAIL_REPORT_RETENTION_DAYS,
    now: Optional[datetime] = None,
) -> int:
    """清理 reports/ 下超过 keep_days 的邮件侧报告产物。"""
    if keep_days < 0 or not reports_dir.exists():
        return 0

    removed = purge_named_artifacts(
        reports_dir,
        EMAIL_REPORT_PATTERNS,
        keep_days,
        now=now or datetime.now(),
    )

    if removed:
        logger.info(f"🧹 已清理 {removed} 份超过 {keep_days} 天的邮件报告产物")
    return removed


def _send_toast_notification(subject: str, report_path: str) -> None:
    """发送 Windows 桌面通知（静默失败，不影响主流程）"""
    try:
        from subprocess import Popen

        escaped_subject = subject[:80].replace("'", "''").replace('"', '&quot;')
        escaped_file = os.path.basename(report_path).replace("'", "''")
        ps_script = (
            '[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null; '
            '[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] | Out-Null; '
            '$x = New-Object Windows.Data.Xml.Dom.XmlDocument; '
            f'$x.LoadXml(\'<toast><visual><binding template="ToastGeneric">'
            f'<text>Dajian Listing Tool</text>'
            f'<text>{escaped_subject}</text>'
            f'<text>报告已保存: {escaped_file}</text>'
            f'</binding></visual></toast>\'); '
            '$t = [Windows.UI.Notifications.ToastNotification]::new($x); '
            '[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier("Dajian Listing Tool").Show($t)'
        )
        Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps_script],
            creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
        logger.info("🔔 桌面通知已发送")
    except Exception as e:
        logger.debug(f"桌面通知发送失败（可忽略）: {e}")
